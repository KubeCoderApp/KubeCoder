from __future__ import annotations

import base64
import copy
import json
import logging
import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
import yaml

from kubecoder_contracts import (
    EnvIssue,
    EnvMode,
    EnvStatus,
    IssueSeverity,
    ProblemType,
)
from kubecoder_controller import naming
from kubecoder_controller.auth import ClientRegistry, read_control_token, read_self_action_token
from kubecoder_controller.capacity import CapacityService
from kubecoder_controller.change_reconciler import ChangeReconciler
from kubecoder_controller.config import ControllerConfig, Settings
from kubecoder_controller.constants import (
    OVERFLOW_LEASE_ANNOTATION,
    SECRET_CHECKSUMS_ANNOTATION,
)
from kubecoder_controller.env_gate import JobKind, SafePoint
from kubecoder_controller.env_state_stream import EnvStateHub
from kubecoder_controller.environment_service import (
    _BRING_UP_FAILED_DETAIL,
    _CONFIG_REFUSED_TITLE,
    _TEARDOWN_FAILED_DETAIL,
    EnvironmentService,
)
from kubecoder_controller.errors import CAUSE_UNKNOWN, ProblemException
from kubecoder_controller.gitclient import GitError
from kubecoder_controller.image_digests import CACHE_CONFIG_MAP, CACHE_KEY, ImageDigestResolver
from kubecoder_controller.k8s import (
    SERVICE_ADDRESS_POLL_SECONDS,
    SERVICE_ADDRESS_WAIT_SECONDS,
    K8sClient,
)
from kubecoder_controller.live import LiveCache, LivePod, WorkerStatusCache, live_pod_from_obj
from kubecoder_controller.metadata import EnvOp, MetadataStore, new_metadata
from kubecoder_controller.podcomposer import (
    SECRET_FILES_VOLUME_NAME,
    SYSTEM_PERSISTENT_OVERLAY_DIRS,
    PodComposer,
    SecretCatalog,
    deployment_facility_images,
)
from kubecoder_controller.storage import StorageManager
from kubecoder_controller.tunnel_reservations import TunnelReservationService

from .conftest import (
    CATALOG_SECRET_NAME,
    SAMBA_CONFIG_BLOCK,
    SAMPLE_CATALOG_KEYS,
    SAMPLE_CONFIG,
    SAMPLE_DEPLOYMENT_ID,
    SECRET_SERVICE_BLOCK,
    DeferredExecutor,
    FakeCoreV1,
    FakeRegistry,
    InlineExecutor,
    RecordingFleetHub,
    RecordingReclaimClient,
    VirtualClock,
    make_store,
    sample_digest,
    seed_secret_catalog,
    storage_aligned_config,
)

REPO = "pvginkel/DesignAssistant"

# A manifest with one port so the object-apply block creates a main Service — the seam-2
# orphan-reaping tests park at before_pod (objects applied) and assert the teardown reaps it.
_PORTED_MANIFEST = {
    "cwd": "DesignAssistant",
    "ports": [{"name": "web", "port": 5000, "type": "http"}],
}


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
        materialize: bool = False,
    ) -> None:
        self.clones: list[tuple[str, str, str | None]] = []
        self.checkouts: list[tuple[str, str]] = []
        self._manifest = primary_manifest
        self._checkout_manifest = checkout_manifest
        self._fail = fail
        self._first = True
        # When True, model true clone-if-absent presence: create dest/.git on a clone and return
        # False (no-op, not recorded) when it already exists — used by the shared-repo dedup test.
        self._materialize = materialize

    def clone_if_absent(self, url: str, dest: Any, ref: str | None = None) -> bool:
        if self._materialize and (Path(str(dest)) / ".git").is_dir():
            return False  # present checkout — clone-if-absent no-op (D045)
        self.clones.append((url, str(dest), ref))
        if self._fail:
            raise GitError("clone exploded")
        if self._first and self._manifest is not None:
            _write_manifest(dest, self._manifest)
        if self._materialize:
            (Path(str(dest)) / ".git").mkdir(parents=True, exist_ok=True)
        self._first = False
        return True

    def checkout(self, dest: Any, ref: str) -> None:
        self.checkouts.append((str(dest), ref))
        if self._checkout_manifest is not None:
            _write_manifest(dest, self._checkout_manifest)


class Harness:
    def __init__(
        self,
        tmp_path: Path,
        git: Any,
        core: FakeCoreV1,
        executor: Any = None,
        overrides: dict[str, Any] | None = None,
        reclaim: Any = None,
        registry: FakeRegistry | None = None,
    ) -> None:
        config = storage_aligned_config(
            ControllerConfig.model_validate({**SAMPLE_CONFIG, **(overrides or {})}), tmp_path
        )
        settings = Settings(
            config_path=tmp_path / "c.yaml",
            namespace="kubecoder-prd",
            node_name="srvk8s4",
            clients=ClientRegistry({"bot": "t"}),
            github_token="gh",
            catalog_secret_name="kubecoder-secret-catalog",
            deployment_id="2026-07-13 09:41:07Z",
        )
        self.config = config
        self.core = core
        # A clock only a sleep moves, so the teardown pod-gone wait, a create_pod terminating-retry
        # and the wait for a Service's address run instantly — mirrors make_context.
        self.k8s_clock = VirtualClock()
        self.k8s = K8sClient(
            "kubecoder-prd", core, None, clock=self.k8s_clock.now, sleep=self.k8s_clock.sleep
        )
        # The composer's admissible-name source rides THIS harness's cluster, exactly as production
        # wires it off the one K8sClient — so a test can make the catalog unreadable (pop it) or
        # incomplete (reseed it) through ``h.core`` and the composer sees the change.
        if CATALOG_SECRET_NAME not in core.secrets:
            seed_secret_catalog(core, name=CATALOG_SECRET_NAME)
        self.cache = LiveCache()
        self.worker_status_cache = WorkerStatusCache()
        self.meta = MetadataStore(tmp_path)
        self.store = make_store(config, settings, self.meta, self.cache, self.worker_status_cache)
        self.fleet = RecordingFleetHub(self.meta.root)
        self.reconciler = ChangeReconciler(self.store, EnvStateHub(self.store.get), self.fleet)
        # InlineExecutor (synchronous) for the plain path + the seam-1 hook tests; a real
        # ThreadPoolExecutor is threaded in for the genuinely-concurrent seam-2 tests (C-2).
        self.executor = executor or InlineExecutor()
        # 105 — tunnel reservation reclaim over the recording sidecar stub (no network).
        self.storage = StorageManager(config)
        self.reclaim = reclaim or RecordingReclaimClient()
        self.registry = registry or FakeRegistry()
        self.reservations = TunnelReservationService(
            self.meta,
            self.storage,
            self.reclaim,
            tunnel_enabled=config.code_tunnel.enabled,
            max_tunnels=config.max_tunnels,
        )
        self.service = EnvironmentService(
            config=config,
            settings=settings,
            k8s=self.k8s,
            metadata_store=self.meta,
            storage=self.storage,
            composer=PodComposer(
                config,
                "kubecoder-prd",
                SecretCatalog(self.k8s, CATALOG_SECRET_NAME),
                SAMPLE_DEPLOYMENT_ID,
            ),
            git=git,
            capacity=CapacityService(config, settings, self.store, self.k8s),
            store=self.store,
            reconciler=self.reconciler,
            executor=self.executor,
            reservations=self.reservations,
            image_digests=ImageDigestResolver(
                config.digest_registries,
                deployment_facility_images(config),
                self.k8s,
                self.registry.http,
            ),
        )

    def statuses(self) -> list[EnvStatus]:
        """The statuses the reconciler published, in order — the controller ships no typed events,
        so what a client sees is the sequence of projections it was handed."""
        return [e.status for e in self.fleet.published]


def _recorded(h: Harness, env_id: str) -> EnvIssue | None:
    """The env's most recent stored ``error`` entry — where a recorded bring-up/teardown failure
    lives now that ``EnvMetadata.last_error`` is a list (slice 103). These assertions used to read
    the wire's ``Environment.last_error``; that field lost its source in this slice and task 02a
    projects the stored list onto ``Environment.issues`` instead, so they read the record."""
    meta = h.meta.read(env_id)
    return meta.latest_error if meta is not None else None


def _harness(
    tmp_path: Path,
    *,
    git: Any = None,
    core: FakeCoreV1 | None = None,
    executor: Any = None,
    overrides: dict[str, Any] | None = None,
    reclaim: Any = None,
    registry: FakeRegistry | None = None,
) -> Harness:
    return Harness(
        tmp_path, git or WritingGit(), core or FakeCoreV1(), executor, overrides, reclaim, registry
    )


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
    assert EnvStatus.provisioning in h.statuses()


def test_create_makes_service_subfolders_under_sidecars(tmp_path: Path) -> None:
    # TS-05-02: extra repos cloned + service data dirs created under <env-id>/sidecars/<subfolder>
    # (the new sidecars/ parent, D096), not the old bare <env-id>/<subfolder>.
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
    # service subfolders created under sidecars/, not the old bare location
    assert (env_dir / "sidecars" / "postgres").is_dir()
    assert (env_dir / "sidecars" / "minio").is_dir()
    assert not (env_dir / "postgres").exists()
    # this manifest exposes minio:9000 → a Service IS created
    assert env.env_id in h.core.services_named


def test_provisioned_service_dir_is_named_by_the_catalog_key(tmp_path: Path) -> None:
    # The provisioning half of the same derivation the composer's hostPath uses: the catalog KEY
    # names the dir, the only name left once the `subfolder` property is gone (slice 159). The two
    # must agree, or the env gets a sidecar mounting a dir nothing provisioned.
    service = {
        "container": {
            "name": "edge-sidecar",  # deliberately NOT the catalog key
            "image": "registry:5000/edge:latest",
            "resources": {"limits": {"memory": "256Mi"}},
        },
        "dataPath": "/var/lib/edge",
    }
    h = _harness(
        tmp_path,
        git=WritingGit({"cwd": "DesignAssistant", "services": ["edge"]}),
        overrides={"services": {**SAMPLE_CONFIG["services"], "edge": service}},
    )

    env = h.service.create(REPO)
    sidecars = h.meta.env_dir(env.env_id) / "sidecars"

    assert (sidecars / "edge").is_dir()
    assert not (sidecars / "edge-sidecar").exists()


# What a recovery pod's home carries: the controller's system list and the sample default profile's
# `.cache` — never an overlay of the refused env's own profile, manifest or toolchains.
_FLOOR_OVERLAYS = frozenset({*SYSTEM_PERSISTENT_OVERLAY_DIRS, ".cache"})


def test_create_provisions_home_overlays_and_sidecars(tmp_path: Path) -> None:
    # TS-05-01 (CT-06): with the REAL StorageManager, a create provisions <env-id>/home/.cache
    # (the profile's overlay), <env-id>/home/.gradle (a manifest overlay), and
    # <env-id>/sidecars/postgres on disk.
    manifest = {
        "cwd": "DesignAssistant",
        "capabilities": {"github": "rw"},
        "services": ["postgres"],
        "homeOverlays": [".gradle"],
    }
    git = WritingGit(manifest)
    h = _harness(tmp_path, git=git)

    env = h.service.create(REPO)
    env_dir = h.meta.env_dir(env.env_id)

    assert (env_dir / "home" / ".cache").is_dir()  # the profile's overlay
    assert (env_dir / "home" / ".gradle").is_dir()  # manifest overlay
    assert (env_dir / "sidecars" / "postgres").is_dir()


def test_create_provisions_npm_global_overlay(tmp_path: Path) -> None:
    # Reframed by slice 116: .npm-global left the system list, so a manifest homeOverlays
    # ['.npm-global'] is an ORDINARY declared overlay (no longer a verbatim-system dedup) —
    # still succeeds: exactly one <env-id>/home/.npm-global dir, no recorded error, a pod.
    manifest = {
        "cwd": "DesignAssistant",
        "capabilities": {"github": "rw"},
        "homeOverlays": [".npm-global"],
        "ports": [{"name": "web", "port": 5000, "type": "http"}],
    }
    git = WritingGit(manifest)
    h = _harness(tmp_path, git=git)

    env = h.service.create(REPO)
    env_dir = h.meta.env_dir(env.env_id)

    refreshed = h.store.get(env.env_id)
    assert refreshed is not None
    assert refreshed.issues == []  # no recorded error
    assert (env_dir / "home" / ".npm-global").is_dir()
    assert env.env_id in h.core.pods_named  # a pod was applied


def test_create_provisions_toolchain_overlays(tmp_path: Path) -> None:
    # TS-ENV-01 (CT-05): a create selecting a toolchain with home_overlays provisions the toolchain
    # overlay dir under <env-id>/home/<dir> (the widened overlay set reaches ensure_env).
    manifest = {
        "cwd": "DesignAssistant",
        "capabilities": {"github": "rw"},
        "tools": [{"use": "esp-idf"}],
    }
    git = WritingGit(manifest)
    h = _harness(tmp_path, git=git)

    env = h.service.create(REPO)
    env_dir = h.meta.env_dir(env.env_id)

    assert (env_dir / "home" / ".espressif").is_dir()  # the toolchain's home overlay
    assert (env_dir / "home" / ".cache").is_dir()  # the profile's overlay still provisioned


def test_an_unreadable_catalog_enters_recovery_with_a_live_pod(tmp_path: Path) -> None:
    # The first of the two "no pod at all" holes this slice closes (slice 151, R3). An unreadable
    # catalog Secret used to leave a dead environment with a recorded error and nothing to connect
    # to; it now lands the floor pod and the env declares `recovery`, so the operator can reach the
    # environment while the Secret is put right. The refusal still names the CATALOG, not the
    # manifest — their config.yaml is fine, and prose saying otherwise sends them to fix the wrong
    # thing.
    manifest = {"cwd": "DesignAssistant", "capabilities": {"github": "rw"}}
    core = FakeCoreV1()
    h = _harness(tmp_path, git=WritingGit(manifest), core=core)
    core.secrets.pop(CATALOG_SECRET_NAME)  # the catalog Secret is not there

    env = h.service.create(REPO)

    refreshed = h.store.get(env.env_id)
    assert refreshed is not None
    assert refreshed.status != EnvStatus.error
    assert refreshed.mode is EnvMode.recovery
    assert _recorded(h, env.env_id) is None  # a mode, not a recorded error
    assert h.fleet.errored() == set()
    assert env.env_id in h.core.pods_named  # the pod the old behaviour never created
    # …and a pod that can actually start: it names no key of the Secret that is missing. Every
    # catalog reference is a non-optional Secret volume or secretKeyRef, so one here would trade
    # "no pod at all" for a pod the kubelet holds in ContainerCreating — the same dead env, later.
    assert CATALOG_SECRET_NAME not in json.dumps(h.core.pods_named[env.env_id])
    meta = h.meta.read(env.env_id)
    assert meta is not None and meta.recovery_refusal is not None
    assert CATALOG_SECRET_NAME in meta.recovery_refusal
    assert "config.yaml" not in meta.recovery_refusal


def test_a_catalog_missing_an_enumerated_key_enters_recovery(tmp_path: Path) -> None:
    # The deployment invariant is checked at the same seam, and takes the same route: the
    # environment comes up on the floor with the missing key named, rather than not at all.
    manifest = {"cwd": "DesignAssistant", "capabilities": {"github": "rw"}}
    core = FakeCoreV1()
    h = _harness(tmp_path, git=WritingGit(manifest), core=core)
    seed_secret_catalog(
        core, [k for k in SAMPLE_CATALOG_KEYS if k != "github-rw"], name=CATALOG_SECRET_NAME
    )

    env = h.service.create(REPO)

    refreshed = h.store.get(env.env_id)
    assert refreshed is not None and refreshed.status != EnvStatus.error
    assert refreshed.mode is EnvMode.recovery
    assert "github-rw" in (h.meta.read(env.env_id).recovery_refusal or "")
    assert env.env_id in h.core.pods_named


def test_a_catalog_missing_a_deployment_wide_secret_key_enters_recovery(tmp_path: Path) -> None:
    # Slice 232, ruling D1: a deployment-wide secret's key is required of the catalog like a
    # kubeconfig's, so a catalog lacking it lands every bring-up on the floor with the key named —
    # and the floor pod references no catalog key, so it starts.
    manifest = {"cwd": "DesignAssistant"}
    h = _harness(
        tmp_path,
        git=WritingGit(manifest),
        overrides={"secrets": {"JENKINS_TOKEN": "jenkins-token"}},
    )

    env = h.service.create(REPO)

    refreshed = h.store.get(env.env_id)
    assert refreshed is not None and refreshed.status != EnvStatus.error
    assert refreshed.mode is EnvMode.recovery
    assert "jenkins-token" in (h.meta.read(env.env_id).recovery_refusal or "")
    assert CATALOG_SECRET_NAME not in json.dumps(h.core.pods_named[env.env_id])


def test_create_with_a_dangling_toolchain_refuses_before_it_provisions(
    tmp_path: Path,
) -> None:
    # TS-ENV-02 (CT-14), and THE PLACEMENT ASSERTION of slice 153. A create whose manifest names no
    # catalog toolchain lands on the floor in recovery mode rather than starting with the toolchain
    # dropped (099's A9) or dying with nothing applied (the behaviour before it).
    #
    # The validator has to fire in _bring_up's PRE-PROVISION region, not only inside compose():
    # compose is not called until ensure_env has already mkdir'd a dir per overlay and per selected
    # service, so a refusal that landed only there would provision storage for an env that then goes
    # to the floor. Asserted as an exact set — the mirror of
    # test_create_provisions_toolchain_overlays — so a stray dir fails rather than passing a
    # "the one I named is absent" check.
    manifest = {
        "cwd": "DesignAssistant",
        "capabilities": {"github": "rw"},
        "tools": [{"use": "ghost"}],
        "homeOverlays": [".gradle"],
    }
    h = _harness(tmp_path, git=WritingGit(manifest))

    env = h.service.create(REPO)
    env_dir = h.meta.env_dir(env.env_id)

    refreshed = h.store.get(env.env_id)
    assert refreshed is not None
    assert refreshed.status != EnvStatus.error  # the floor pod is up, not a dead env
    assert refreshed.mode is EnvMode.recovery
    assert env.env_id in h.core.pods_named
    assert _recorded(h, env.env_id) is None  # a mode, not a recorded error
    meta = h.meta.read(env.env_id)
    assert meta is not None and meta.recovery_refusal is not None
    assert "ghost" in meta.recovery_refusal
    assert meta.issues == []  # nothing files onto the issue list any more

    # Neither the ghost's overlay nor the manifest's own reaches the disk: the floor declares
    # neither, and the refusal preceded ensure_env.
    provisioned = {p.name for p in (env_dir / "home").iterdir()}
    assert provisioned == _FLOOR_OVERLAYS
    pod = h.core.pods_named[env.env_id]
    mounted = {
        v["name"]
        for v in pod["spec"]["volumes"]
        if v["name"].startswith("home-") and "hostPath" in v
    }
    assert mounted == {f"home-{d.lstrip('.')}" for d in provisioned}


def _issue_texts(h: Harness, env_id: str) -> list[str]:
    """Every stored issue as one searchable string, in list order."""
    meta = h.meta.read(env_id)
    assert meta is not None
    return [f"{issue.title} {issue.detail or ''}" for issue in meta.issues]


@pytest.mark.parametrize(
    ("key", "value", "needle"),
    [
        ("profile", "ghost-profile", "ghost-profile"),
        ("services", ["ghost-service"], "ghost-service"),
        ("secrets", {"OPENAI_API_KEY": "ghost-key"}, "ghost-key"),
        ("secretFiles", ["ghost-file-key"], "ghost-file-key"),
        ("tools", [{"use": "ghost-toolchain"}], "ghost-toolchain"),
    ],
)
def test_create_with_a_dangling_catalog_name_enters_recovery(
    tmp_path: Path, key: str, value: Any, needle: str
) -> None:
    # TS-ENV-05, restored by slice 153 with recovery as the destination. Every catalog-backed name a
    # manifest can author — the profile, a services entry, a secrets VALUE, a secretFiles key, a
    # tools selector — takes the SAME cold-path route: the floor pod, `recovery`, and the refusal on
    # the durable mode naming what does not resolve. Parametrized over every name because "one
    # validator, one destination" is precisely the ruling, and a per-name test cannot pin it.
    manifest = {"cwd": "DesignAssistant", "capabilities": {"github": "rw"}, key: value}
    h = _harness(tmp_path, git=WritingGit(manifest))

    env = h.service.create(REPO)

    refreshed = h.store.get(env.env_id)
    assert refreshed is not None
    assert refreshed.status != EnvStatus.error
    assert refreshed.mode is EnvMode.recovery
    assert env.env_id in h.core.pods_named  # the floor pod WAS applied — the env is reachable
    floor_volumes = {v["name"] for v in h.core.pods_named[env.env_id]["spec"]["volumes"]}
    assert SECRET_FILES_VOLUME_NAME not in floor_volumes  # the floor lists no secret file
    assert _recorded(h, env.env_id) is None
    meta = h.meta.read(env.env_id)
    assert meta is not None
    assert needle in (meta.recovery_refusal or "")
    assert meta.issues == []


def test_a_manifest_carrying_two_faults_refuses_once(tmp_path: Path) -> None:
    # Re-pointed four times: task 03a made this test's former fatal half (an unknown toolchain
    # `use`) a degrade, slice 128 made the refusal itself one, slice 151 made it RECOVERY, and 153
    # makes the dangling name refuse too. What must not blur is that the operator gets ONE story:
    # the pre-provision validators run in order and the first refusal is the whole message, so a
    # manifest with a dangling profile AND an unrealizable overlay lands on the floor with one
    # refusal, not a pile of entries alongside it.
    manifest = {
        "cwd": "DesignAssistant",
        "capabilities": {"github": "rw"},
        "profile": "ghost-profile",
        "homeOverlays": [".Foo"],
    }
    h = _harness(tmp_path, git=WritingGit(manifest))

    env = h.service.create(REPO)

    meta = h.meta.read(env.env_id)
    assert env.env_id in h.core.pods_named  # the environment runs, on the floor
    assert _recorded(h, env.env_id) is None
    assert meta is not None
    assert meta.issues == []
    assert meta.mode is EnvMode.recovery
    assert "ghost-profile" in (meta.recovery_refusal or "")
    # The negative half is the pin: `.Foo` derives the volume name `home-Foo`, which is what
    # validate_home_overlays' DNS-1123 raise would name. Its absence proves the second validator
    # never ran and nothing accumulated both messages into one refusal.
    assert "home-Foo" not in (meta.recovery_refusal or "")


# --- slice 110 T3: a bring-up chown failure stores a warning ----------------------------


def test_bring_up_state_chown_failure_stores_warning(tmp_path: Path, monkeypatch) -> None:
    # CT-04: a bring-up whose state/ chown fails comes up Ready + green but stores exactly one
    # `warning` naming the Start/Reset remedy — the pod started, so by the D165 demarcation it is a
    # warning and the prose, not the severity, carries the weight (qa_log Q2). has_error stays
    # False, so status is NOT derived error (a warning is not an error). It also SURVIVES the
    # successful attempt — _clear_error_on_success drops only errors.
    h = _harness(tmp_path)
    monkeypatch.setattr(h.service._storage, "_chown_state_tree", lambda state: False)

    env = h.service.create(REPO)

    refreshed = h.store.get(env.env_id)
    assert refreshed is not None and refreshed.status != EnvStatus.error  # Ready, not error
    assert env.env_id in h.core.pods_named  # a pod WAS applied — the env runs
    meta = h.meta.read(env.env_id)
    assert meta is not None and meta.has_error is False  # a warning is not an error
    warnings = [i for i in meta.issues if i.severity == IssueSeverity.warning]
    assert len(warnings) == 1
    assert warnings[0].time is not None  # stored + timed, unlike the live producers' time=None
    prose = f"{warnings[0].title} {warnings[0].detail}"
    assert "state" in prose.lower()  # names the failed tree
    assert "Start" in prose and "Reset" in prose  # names the remedy


def test_bring_up_work_chown_failure_stores_warning(tmp_path: Path, monkeypatch) -> None:
    # The work/ half of CT-04: chown_env_work is called straight from _bring_up, so its failure
    # signal returns directly — one warning naming the /work tree and the Start/Reset remedy.
    h = _harness(tmp_path)
    monkeypatch.setattr(h.service._storage, "chown_env_work", lambda env_id: False)

    env = h.service.create(REPO)

    refreshed = h.store.get(env.env_id)
    assert refreshed is not None and refreshed.status != EnvStatus.error
    meta = h.meta.read(env.env_id)
    assert meta is not None and meta.has_error is False
    warnings = [i for i in meta.issues if i.severity == IssueSeverity.warning]
    assert len(warnings) == 1
    prose = f"{warnings[0].title} {warnings[0].detail}"
    assert "work" in prose.lower()
    assert "Start" in prose and "Reset" in prose


def test_clean_bring_up_appends_no_chown_warning(tmp_path: Path) -> None:
    # The negative: a normal bring-up (the real chown no-ops as the home uid, signalling success)
    # stores NO chown warning — the warning is filed only on a genuine OSError signal.
    h = _harness(tmp_path)

    env = h.service.create(REPO)

    refreshed = h.store.get(env.env_id)
    assert refreshed is not None and refreshed.status != EnvStatus.error
    assert _issue_texts(h, env.env_id) == []


def test_chown_warning_cleared_on_next_start(tmp_path: Path, monkeypatch) -> None:
    # The clear half of the lifecycle (rule 1/2): a subsequent /start clears the previous attempt's
    # entries first, so a chown that succeeds on the retry leaves the env with no chown warning —
    # one entry per problem, not one per restart.
    h = _harness(tmp_path)
    monkeypatch.setattr(h.service._storage, "_chown_state_tree", lambda state: False)
    env = h.service.create(REPO)
    assert len(_issue_texts(h, env.env_id)) == 1  # the warning is stored

    monkeypatch.undo()  # the retry's state chown succeeds
    h.meta.set_op(env.env_id, EnvOp.stop)
    h.service.start(env.env_id)  # re-drive: a clean bring-up

    assert _issue_texts(h, env.env_id) == []  # cleared, and no new warning


def test_an_unknown_service_refuses_before_a_data_directory_is_provisioned(
    tmp_path: Path,
) -> None:
    # CT-12's sixth site, restored as a refusal. `_service_subfolders` runs BEFORE compose, off
    # the manifest's own service names, so nothing there re-checks the catalog — the validator
    # refusing ahead of it in the same region is what keeps an unknown name from being provisioned.
    # The assertion is the disk: a refused create mkdir's NO sidecars dir at all — not even for the
    # sibling service that would have resolved — because the floor declares none.
    manifest = {
        "cwd": "DesignAssistant",
        "capabilities": {"github": "rw"},
        "services": ["ghost-service", "postgres"],
    }
    h = _harness(tmp_path, git=WritingGit(manifest))

    env = h.service.create(REPO)

    assert not (h.meta.env_dir(env.env_id) / "sidecars").exists()
    init_names = {c["name"] for c in h.core.pods_named[env.env_id]["spec"]["initContainers"]}
    assert "ghost-service" not in init_names and "postgres" not in init_names
    meta = h.meta.read(env.env_id)
    assert meta is not None and meta.mode is EnvMode.recovery
    assert "ghost-service" in (meta.recovery_refusal or "")


def test_a_service_whose_declared_key_is_present_composes_and_gets_its_data_directory(
    tmp_path: Path,
) -> None:
    # The positive half, kept: a catalog service whose declared key the live catalog DOES hold
    # composes normally and gets its data directory, so the refusal below cannot pass by
    # provisioning nothing for everyone.
    service = {**copy.deepcopy(SECRET_SERVICE_BLOCK), "secrets": {"GITHUB_TOKEN": "github-rw"}}
    manifest = {
        "cwd": "DesignAssistant",
        "capabilities": {"github": "rw"},
        "services": ["gitproxy", "postgres"],
    }
    h = _harness(
        tmp_path,
        git=WritingGit(manifest),
        overrides={"services": {**SAMPLE_CONFIG["services"], "gitproxy": service}},
    )

    env = h.service.create(REPO)

    sidecars = h.meta.env_dir(env.env_id) / "sidecars"
    init_names = {c["name"] for c in h.core.pods_named[env.env_id]["spec"]["initContainers"]}
    assert sorted(p.name for p in sidecars.iterdir()) == ["gitproxy", "postgres"]
    assert "gitproxy" in init_names
    assert _issue_texts(h, env.env_id) == []
    assert h.meta.read(env.env_id).mode is EnvMode.normal


def test_a_service_entry_declaring_an_absent_catalog_key_refuses(tmp_path: Path) -> None:
    # The fifth name, and the one the operator's own file cannot show them: the CATALOG entry
    # declares a key the live catalog does not hold. Slice 135 dropped the service whole; 153
    # refuses, and the refusal names the service and the key so the message is actionable from
    # inside the floor pod.
    service = {
        **copy.deepcopy(SECRET_SERVICE_BLOCK),
        "secrets": {"GITHUB_TOKEN": "unseeded-catalog-key"},
    }
    manifest = {
        "cwd": "DesignAssistant",
        "capabilities": {"github": "rw"},
        "services": ["gitproxy", "postgres"],
    }
    h = _harness(
        tmp_path,
        git=WritingGit(manifest),
        overrides={"services": {**SAMPLE_CONFIG["services"], "gitproxy": service}},
    )

    env = h.service.create(REPO)

    assert not (h.meta.env_dir(env.env_id) / "sidecars").exists()
    meta = h.meta.read(env.env_id)
    assert meta is not None and meta.mode is EnvMode.recovery
    refusal = meta.recovery_refusal or ""
    assert "gitproxy" in refusal and "unseeded-catalog-key" in refusal


def test_the_attempt_resolves_the_catalog_once_and_decides_on_that_answer(
    tmp_path: Path,
) -> None:
    # Why the attempt resolves the catalog ONCE and hands the set to both the validator and compose.
    # The validator runs before the slow clone/chown region and compose after it, so two reads of a
    # Secret that can be rewritten at any moment could straddle one attempt — admitting a name on
    # the first read and refusing it on the second, with the env's storage already provisioned in
    # between.
    class _CatalogGainingAKey(FakeCoreV1):
        """The catalog Secret gains ``late-key`` immediately after its first read."""

        def __init__(self) -> None:
            super().__init__()
            self.catalog_reads = 0

        def read_namespaced_secret(self, name: str, _ns: str, **kw: Any) -> Any:
            secret = super().read_namespaced_secret(name, _ns, **kw)
            if name == CATALOG_SECRET_NAME:
                self.catalog_reads += 1
                seed_secret_catalog(
                    self, [*SAMPLE_CATALOG_KEYS, "late-key"], name=CATALOG_SECRET_NAME
                )
            return secret

    service = {**copy.deepcopy(SECRET_SERVICE_BLOCK), "secrets": {"GITHUB_TOKEN": "late-key"}}
    manifest = {
        "cwd": "DesignAssistant",
        "capabilities": {"github": "rw"},
        "services": ["gitproxy", "postgres"],
    }
    core = _CatalogGainingAKey()
    h = _harness(
        tmp_path,
        git=WritingGit(manifest),
        core=core,
        overrides={"services": {**SAMPLE_CONFIG["services"], "gitproxy": service}},
    )

    env = h.service.create(REPO)

    assert core.catalog_reads == 1  # the mechanism: one resolution, consumed by every decision
    # ...and the behaviour it buys — the whole attempt took the first read's answer, so the env is
    # on the floor with nothing half-provisioned against a later one.
    meta = h.meta.read(env.env_id)
    assert meta is not None and meta.mode is EnvMode.recovery
    assert not (h.meta.env_dir(env.env_id) / "sidecars").exists()


def test_the_card_of_a_recovery_env_renders_under_a_divergent_on_disk_profile(
    tmp_path: Path,
) -> None:
    # The projection half of the rip-out (slice 153's ruling of that name).
    # `store._composed_profile_name` is KEPT: the projection reads the ON-DISK file, which for
    # exactly this population names a
    # profile the catalog does not hold — and `EnvironmentBuilder.build` indexes `profiles[...]`
    # with a deliberate subscript. Without the fallback the env card raises KeyError for precisely
    # the envs this slice routes to the floor, taking out the surface the dev has to read to fix it.
    manifest = {
        "cwd": "DesignAssistant",
        "capabilities": {"github": "rw"},
        "profile": "ghost-profile",
        "services": ["ghost-service"],
    }
    h = _harness(tmp_path, git=WritingGit(manifest))

    env = h.service.create(REPO)

    card = h.store.get(env.env_id)
    assert card is not None  # it RENDERS — no KeyError out of the projection
    assert card.profile == "claude-dev"  # the default, never a name the catalog lacks
    assert card.mode is EnvMode.recovery
    # ...and the refusal is what the operator reads on the card, as the recovery-mode error.
    errors = [i for i in card.issues if i.severity is IssueSeverity.error]
    assert len(errors) == 1
    assert "ghost-profile" in (errors[0].detail or "")


def _cache_composed_pod(h: Harness, env_id: str, *, ready: bool = False) -> None:
    """Put the pod composition actually applied into the live cache, through the watch's own
    extraction — the seam the projection reads (it holds no k8s client of its own). ``ready`` stands
    in for the status the cluster would attach, which the composed body carries no field for."""
    pod = live_pod_from_obj(h.core.pods_named[env_id])
    h.cache.set_pod(env_id, replace(pod, phase="Running", ready=True) if ready else pod)


def _diverged_service_env(tmp_path: Path, git_manifest: dict) -> tuple[Harness, str]:
    """An env whose ON-DISK config.yaml selects a service its running pod was not composed with.

    The ordinary mid-edit divergence slice 142 R1's filter exists for, and the only way to reach
    that population now that a dangling name refuses: the pod was composed from a manifest naming
    only `postgres`, and the dev has since edited the file to add `gitproxy` — a perfectly
    resolvable service the env simply is not running yet. Only a restart applies it.
    """
    h = _harness(
        tmp_path,
        git=WritingGit(git_manifest),
        overrides={
            "services": {
                **SAMPLE_CONFIG["services"],
                "gitproxy": copy.deepcopy(SECRET_SERVICE_BLOCK),
            }
        },
    )
    env = h.service.create(REPO)
    _on_disk(h, env.env_id, {**git_manifest, "services": ["gitproxy", "postgres"]})
    return h, env.env_id


_DIVERGED_MANIFEST = {
    "cwd": "DesignAssistant",
    "capabilities": {"github": "rw"},
    "services": ["postgres"],
}


def test_the_card_drops_a_service_the_pod_does_not_run(tmp_path: Path) -> None:
    # Slice 142 (#447), KEPT by slice 153 (R7): a service the live pod does not run is not listed as
    # ready with port links that reach nothing. The card is assembled by store.EnvironmentBuilder,
    # which holds no k8s client on purpose (test_the_read_path_never_resolves_the_catalog) — it
    # reads the divergence back off the container names of the pod that was actually applied. No
    # posture on the compose side removes this: the on-disk file can always be ahead of the pod.
    h, env_id = _diverged_service_env(tmp_path, _DIVERGED_MANIFEST)
    _cache_composed_pod(h, env_id, ready=True)

    card = h.store.get(env_id)
    assert card is not None
    assert [s.name for s in card.services] == ["postgres"]
    assert card.services[0].state == "ready"  # the service the pod DOES run is untouched
    assert "gitproxy" not in {
        c["name"] for c in h.core.pods_named[env_id]["spec"]["initContainers"]
    }


def test_the_card_drops_a_service_the_starting_pod_does_not_run(tmp_path: Path) -> None:
    # The same divergence while the pod is still coming up: the filter is gated on the pod's
    # PRESENCE, not on its readiness, so a starting env must not list the extra service either —
    # `pending` with port links that reach nothing is the same lie the ready card stopped telling,
    # only quieter. The services that survive keep the `pending` a not-yet-ready pod gives them.
    h, env_id = _diverged_service_env(tmp_path, _DIVERGED_MANIFEST)
    _cache_composed_pod(h, env_id)  # the pod exists and has not reached Ready

    card = h.store.get(env_id)
    assert card is not None
    assert [s.name for s in card.services] == ["postgres"]
    assert card.services[0].state == "pending"


def test_the_card_keeps_a_service_whose_container_declares_its_own_name(
    tmp_path: Path,
) -> None:
    # The failure mode the filter has to design out: dropping a service the pod DOES run.
    # ``_service_sidecar`` only ``setdefault``s the container name, so a catalog entry declaring its
    # own ``container.name`` composes under THAT name — the projection matches what composition
    # emits, not the name the manifest selected it by. State and exposed-port URLs are the filter's
    # business to leave alone.
    service = {
        "container": {
            "name": "edge-sidecar",  # deliberately NOT the catalog key
            "image": "registry:5000/edge:latest",
            "resources": {"limits": {"memory": "256Mi"}},
        },
        "ports": [{"port": 8080, "type": "http"}],
    }
    manifest = {
        "cwd": "DesignAssistant",
        "services": [{"use": "edge", "expose": [8080]}, "postgres"],
    }
    h = _harness(
        tmp_path,
        git=WritingGit(manifest),
        overrides={"services": {**SAMPLE_CONFIG["services"], "edge": service}},
    )

    env = h.service.create(REPO)
    _cache_composed_pod(h, env.env_id, ready=True)

    card = h.store.get(env.env_id)
    assert card is not None
    assert [s.name for s in card.services] == ["edge", "postgres"]
    edge = card.services[0]
    assert edge.state == "ready"
    assert edge.exposed_ports[0].url == f"http://{env.env_id}.home:8080"
    assert "edge-sidecar" in {
        c["name"] for c in h.core.pods_named[env.env_id]["spec"]["initContainers"]
    }
    assert _issue_texts(h, env.env_id) == []  # nothing was dropped


def test_a_pod_less_env_still_lists_the_services_its_config_selects(
    tmp_path: Path,
) -> None:
    # The accepted gap ruled in slice 142: with no pod there is no composition to filter against, so
    # the projection lists what the on-disk config selects, exactly as it did before. Harmless —
    # such an env claims neither `ready` nor a reachable port link — and a compose-time record would
    # be stale here anyway: it describes the last run, not what the next start composes.
    h, env_id = _diverged_service_env(tmp_path, _DIVERGED_MANIFEST)
    h.cache.set_pod(env_id, None)  # no pod snapshot to filter against

    card = h.store.get(env_id)
    assert card is not None
    assert [s.name for s in card.services] == ["gitproxy", "postgres"]
    assert all(s.state == "pending" for s in card.services)


# 'cache' is the alternate-dotting bypass (derived home-cache collides with the profile's .cache on
# the DERIVED name even though the authored string differs — M1); '.local' is the ImageVolume
# tier. 'npm-global' is NO LONGER here — .npm-global left the system list (slice 116), so the
# spelling collides with nothing and is a valid ordinary overlay.
@pytest.mark.parametrize("bad_overlay", ["...", "cache", ".local"])
def test_create_invalid_overlay_enters_recovery_and_persists_no_refused_overlay(
    tmp_path: Path, bad_overlay: str
) -> None:
    # TS-05-03 (Major #1), under slice 151: a create whose manifest carries an unrealizable
    # home_overlays entry no longer sits in `error` with no pod — it comes up on the floor. The
    # GUARD is what must not regress with it: the floor declares no overlays, so the refused one is
    # ignored rather than admitted — no <env-id>/home/<bad> dir on disk, and nothing but the
    # controller's own system tier and the default profile's overlays mounted into the pod.
    manifest = {
        "cwd": "DesignAssistant",
        "capabilities": {"github": "rw"},
        "homeOverlays": [bad_overlay],
    }
    git = WritingGit(manifest)
    h = _harness(tmp_path, git=git)

    env = h.service.create(REPO)
    env_id = env.env_id
    env_dir = h.meta.env_dir(env_id)

    refreshed = h.store.get(env_id)
    assert refreshed is not None
    assert refreshed.status != EnvStatus.error
    assert _recorded(h, env_id) is None
    assert h.fleet.errored() == set()
    assert env_id in h.core.pods_named  # the environment runs
    meta = h.meta.read(env_id)
    assert meta is not None and meta.mode is EnvMode.recovery
    assert bad_overlay in (meta.recovery_refusal or "")
    # no stray home/<bad> dir was mkdir'd, and the pod mounts the floor's overlays and nothing else
    assert not (env_dir / "home" / bad_overlay).exists()
    pod = h.core.pods_named[env_id]
    mounted = {
        v["name"]
        for v in pod["spec"]["volumes"]
        if v["name"].startswith("home-") and "hostPath" in v
    }
    assert mounted == {f"home-{d.lstrip('.')}" for d in _FLOOR_OVERLAYS}


def test_a_collision_with_the_env_profile_overlays_recovers_onto_the_default_profile(
    tmp_path: Path,
) -> None:
    # A manifest overlay deriving the volume of one of its own profile's overlays (`lean` beside
    # the profile's `.lean`) refuses the env into recovery mode, naming both sources, and the floor
    # pod is applied: composed with the DEFAULT profile, so the default's overlays are provisioned
    # and mounted, and neither the env's profile's nor its manifest's are.
    lean = {
        "mainContainer": copy.deepcopy(SAMPLE_CONFIG["profiles"]["claude-dev"]["mainContainer"]),
        "homeOverlays": [".lean"],
    }
    manifest = {
        "profile": "lean-dev",
        "cwd": "DesignAssistant",
        "capabilities": {"github": "rw"},
        "homeOverlays": [".gradle", "lean"],
    }
    h = _harness(
        tmp_path,
        git=WritingGit(manifest),
        overrides={"profiles": {**SAMPLE_CONFIG["profiles"], "lean-dev": lean}},
    )

    env = h.service.create(REPO)
    env_dir = h.meta.env_dir(env.env_id)

    meta = h.meta.read(env.env_id)
    assert meta is not None and meta.mode is EnvMode.recovery
    refusal = meta.recovery_refusal or ""
    assert "manifest home overlay 'lean'" in refusal
    assert "profile 'lean-dev' home overlay '.lean'" in refusal
    assert _recorded(h, env.env_id) is None
    assert {p.name for p in (env_dir / "home").iterdir()} == _FLOOR_OVERLAYS
    pod = h.core.pods_named[env.env_id]
    mounted = {
        v["name"]
        for v in pod["spec"]["volumes"]
        if v["name"].startswith("home-") and "hostPath" in v
    }
    assert mounted == {f"home-{d.lstrip('.')}" for d in _FLOOR_OVERLAYS}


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
    # the postgres service it declares (and its subfolder on disk, under sidecars/ — D096)
    assert (env_dir / "sidecars" / "postgres").is_dir()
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


def test_create_with_more_offloaded_ports_than_fit_enters_recovery(tmp_path: Path) -> None:
    # Without an HTTPS proxy each such port takes a number of the worker's, and there are 40. The
    # refusal comes before anything is provisioned, so the extra repo is not cloned either.
    ports = [
        {"name": f"web-{i}", "port": 5000 + i, "type": "http", "sslOffload": True}
        for i in range(41)
    ]
    extra = {"url": "https://github.com/pvginkel/Extra"}
    git = WritingGit({"cwd": "DesignAssistant", "ports": ports, "repos": [extra]})
    h = _harness(tmp_path, git=git, overrides={"exposure": {}})

    env = h.service.create(REPO)

    meta = h.meta.read(env.env_id)
    assert env.env_id in h.core.pods_named  # the environment runs, on the floor
    assert meta is not None and meta.mode is EnvMode.recovery
    assert "has room for 40" in (meta.recovery_refusal or "")
    assert [url for url, _, _ in git.clones] == [f"https://github.com/{REPO}.git"]


def test_create_enters_recovery_on_a_corrupt_manifest(tmp_path: Path) -> None:
    # The headline: a corrupt .kubecoder/config.yaml no longer prevents the environment from
    # loading. The env comes up in recovery mode, and the parse error rides the DECLARED mode
    # rather than a STORED error entry — a stored one makes `has_error` true and the env would
    # derive `error` with a healthy pod under it, which is what recovery mode exists to end.
    git = WritingGit("this: [is not: valid")  # malformed YAML in the clone
    h = _harness(tmp_path, git=git)

    env = h.service.create(REPO)

    refreshed = h.store.get(env.env_id)
    assert refreshed is not None
    assert refreshed.status != EnvStatus.error
    assert _recorded(h, env.env_id) is None
    assert h.fleet.errored() == set()
    assert env.env_id in h.core.pods_named  # the pod the old behaviour never created
    meta = h.meta.read(env.env_id)
    assert meta is not None and meta.mode is EnvMode.recovery
    # the message itself, not a fixed prose stand-in
    assert "not valid YAML" in (meta.recovery_refusal or "")


def test_a_refused_manifest_is_left_on_disk_exactly_as_written(tmp_path: Path) -> None:
    # THE CONSTRAINT ensure_manifest's absent-file write must not reach: falling back to defaults
    # for a PRESENT but invalid file must not overwrite it. That file is what the operator is about
    # to fix, which is the whole point of R1.
    corrupt = "this: [is not: valid"
    h = _harness(tmp_path, git=WritingGit(corrupt))

    env = h.service.create(REPO)

    on_disk = h.meta.env_dir(env.env_id) / "work" / "DesignAssistant" / ".kubecoder" / "config.yaml"
    assert on_disk.read_text(encoding="utf-8") == corrupt


def test_a_fixed_manifest_leaves_recovery_on_the_next_bring_up(tmp_path: Path) -> None:
    # The journey's tail half: the dev reads the refusal, fixes the file, and the next bring-up
    # composes it as it now stands (its port reaches the Service) — which is the ONLY way out of
    # recovery. A re-bring-up never re-clones, so the fixed file is read straight from the checkout
    # (D045).
    h = _harness(tmp_path, git=WritingGit("this: [is not: valid"))
    env_id = h.service.create(REPO).env_id
    assert h.meta.read(env_id).mode is EnvMode.recovery

    _write_manifest(
        h.meta.env_dir(env_id) / "work" / "DesignAssistant",
        {"cwd": "DesignAssistant", "ports": [{"name": "web", "port": 5000, "type": "http"}]},
    )
    h.meta.set_op(env_id, EnvOp.stop)
    h.service.start(env_id)

    meta = h.meta.read(env_id)
    assert meta.mode is EnvMode.normal
    assert meta.recovery_refusal is None  # the refusal goes with the mode it explained
    assert h.store.get(env_id).ports[0].port == 5000
    assert env_id in h.core.services_named  # the declared port reached a real Service


def test_the_mode_survives_an_op_transition_and_a_still_refused_manifest(
    tmp_path: Path,
) -> None:
    # THE LOAD-BEARING RULE (R2), from the other side: nothing but a bring-up writes the mode. A
    # `stop` — which is what a restart's first half is — leaves the env in recovery, so a merely
    # stopped recovery env never reads as a normal one, and the next attempt over a still-broken
    # file re-declares the same mode from its own outcome.
    h = _harness(tmp_path, git=WritingGit("this: [is not: valid"))
    env_id = h.service.create(REPO).env_id
    h.meta.set_op(env_id, EnvOp.stop)
    assert h.meta.read(env_id).mode is EnvMode.recovery  # set_op is NOT a clearer

    h.service.start(env_id)

    assert h.meta.read(env_id).mode is EnvMode.recovery


def test_a_refused_manifest_lands_the_constant_floor_pod(tmp_path: Path) -> None:
    # R3 END TO END, through a real bring-up: a manifest that declares a service, a port, a tool, a
    # home overlay and a shared repo — and ONE unrealizable overlay, so the whole file is refused
    # before provisioning. What the pod holds is the floor and only the floor: nothing the file
    # declared is provisioned, cloned or composed, and the checkout the dev has to fix is on disk
    # under the mount.
    git = WritingGit(
        {
            "cwd": "DesignAssistant",
            "capabilities": {"github": "rw"},
            "homeOverlays": [".gradle", ".."],  # the second entry refuses the file
            "services": ["postgres"],
            "ports": [{"name": "web", "port": 5000, "type": "http"}],
            "repos": [_SHARED_EXTRA],
        }
    )
    h = _harness(tmp_path, git=git)

    env = h.service.create(REPO)
    env_dir = h.meta.env_dir(env.env_id)
    pod = h.core.pods_named[env.env_id]

    assert h.meta.read(env.env_id).mode is EnvMode.recovery
    assert [c["name"] for c in pod["spec"]["containers"]] == ["dev"]  # no service/tool sidecars
    assert env.env_id not in h.core.services_named  # no ports → no Service
    assert not (env_dir / "sidecars" / "postgres").exists()  # no service data directory
    assert not (env_dir / "home" / ".gradle").exists()  # no declared overlay
    assert len(git.clones) == 1  # the primary only — the shared repo was never cloned
    # …and the file the dev is here to fix is on disk, under the /work mount the floor carries
    assert (env_dir / "work" / "DesignAssistant" / ".kubecoder" / "config.yaml").is_file()
    dev = pod["spec"]["containers"][0]
    assert "/work" in [m["mountPath"] for m in dev["volumeMounts"]]
    assert "GH_TOKEN" not in [e["name"] for e in dev["env"]]  # R4: no grant in recovery


def test_a_clean_bring_up_declares_normal_mode(tmp_path: Path) -> None:
    # The other half of R2's one write: every bring-up declares its own outcome, so the ordinary
    # path is not "leaves the mode alone" but "writes `normal`" — which is what makes a successful
    # attempt the ONLY exit from recovery.
    h = _harness(tmp_path, git=WritingGit({"cwd": "DesignAssistant"}))

    env = h.service.create(REPO)

    meta = h.meta.read(env.env_id)
    assert meta.mode is EnvMode.normal
    assert meta.recovery_refusal is None
    assert h.store.get(env.env_id).mode is EnvMode.normal


def test_create_records_error_on_clone_failure(tmp_path: Path) -> None:
    h = _harness(tmp_path, git=WritingGit(fail=True))
    env = h.service.create(REPO)
    refreshed = h.store.get(env.env_id)
    recorded = _recorded(h, env.env_id)
    assert refreshed is not None and refreshed.status == EnvStatus.error
    assert recorded.title == "environment bring-up failed"


def test_bring_up_reserved_tool_name_enters_recovery(tmp_path: Path) -> None:
    # compose()'s OWN refusal — the half of the fault class that cannot be caught before
    # provisioning, since it is only reachable with the clones already on disk. A tool whose name
    # collides with a controller-reserved container name ('dev', the SAMPLE_CONFIG dev/main
    # container — NOT a service name, which would trip the contract validator at manifest-read
    # instead) makes compose() raise ManifestInvalid; the env is recomposed on the floor, which
    # declares no tools, so no refused container reaches the pod that is applied.
    git = WritingGit(
        {
            "cwd": "DesignAssistant",
            "tools": [
                {
                    "name": "dev",  # collides with the reserved dev/main container name
                    "image": "registry:5000/x:latest",
                    "resources": {"limits": {"memory": "1Gi"}},
                }
            ],
        }
    )
    h = _harness(tmp_path, git=git)

    env = h.service.create(REPO)

    refreshed = h.store.get(env.env_id)
    assert refreshed is not None
    assert refreshed.status != EnvStatus.error
    assert _recorded(h, env.env_id) is None
    meta = h.meta.read(env.env_id)
    assert meta is not None and meta.mode is EnvMode.recovery
    pod = h.core.pods_named[env.env_id]
    assert [c["name"] for c in pod["spec"]["containers"]] == ["dev"]  # the tool never composed


def test_bring_up_colliding_service_ports_enters_recovery(tmp_path: Path) -> None:
    # CT-04 under slice 151: a manifest whose emitted Service-port-name set collides only after the
    # tcp/udp split ('dual-tcp' app port + a 'dual' tcp/udp app port → two 'dual-tcp' entries)
    # makes compose() raise ManifestInvalid inside _bring_up. Recovery recomposes on the floor,
    # which declares no ports at all — so the env runs and the colliding port set still never
    # reaches a k8s Service create/replace.
    git = WritingGit(
        {
            "cwd": "DesignAssistant",
            "ports": [
                {"name": "dual-tcp", "port": 5000, "type": "tcp"},
                {"name": "dual", "port": 6000, "type": "tcp/udp"},
            ],
        }
    )
    h = _harness(tmp_path, git=git)

    env = h.service.create(REPO)

    refreshed = h.store.get(env.env_id)
    assert refreshed is not None
    assert refreshed.status != EnvStatus.error
    assert _recorded(h, env.env_id) is None
    meta = h.meta.read(env.env_id)
    assert meta is not None and meta.mode is EnvMode.recovery
    assert env.env_id in h.core.pods_named  # the environment runs…
    # …port-less, on the floor: the colliding set reached no Service
    assert env.env_id not in h.core.services_named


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


# --- kill (slice 051) ------------------------------------------------------------------


def test_kill_force_deletes_pod_where_stop_is_graceful(tmp_path: Path) -> None:
    # CT-01/CT-06: at the k8s seam, kill passes a zero-grace deletion option
    # (grace_period_seconds=0) where stop passes none — the forced deletion is the sole
    # behavioural difference from stop.
    h = _harness(tmp_path)
    env = h.service.create(REPO)
    _running(h, env.env_id)

    h.service.kill(env.env_id)
    assert h.core.pod_delete_kwargs[env.env_id].get("grace_period_seconds") == 0

    other = h.service.create(REPO)
    _running(h, other.env_id)
    h.service.stop(other.env_id)
    assert "grace_period_seconds" not in h.core.pod_delete_kwargs[other.env_id]


def test_kill_sets_op_stop_and_derives_stopped_once_pod_gone(tmp_path: Path) -> None:
    # CT-02: kill records op=stop so a killed env (pod gone, no cache entry) derives stopped — it
    # converges to stopped, whatever transitional state it was in, and is not re-created.
    h = _harness(tmp_path)
    env = h.service.create(REPO)  # no pod in cache

    result = h.service.kill(env.env_id)

    assert h.meta.read(env.env_id).op == EnvOp.stop
    assert ("pod", env.env_id) in h.core.deleted
    assert result.status == EnvStatus.stopped


def test_kill_is_idempotent_200_when_pod_less(tmp_path: Path) -> None:
    # CT-03: kill on an already-stopped (pod-less) env is a no-op success deriving stopped → 200.
    h = _harness(tmp_path)
    env = h.service.create(REPO)
    h.meta.set_op(env.env_id, EnvOp.stop)  # no pod in cache → stopped

    result = h.service.kill(env.env_id)
    assert result.status == EnvStatus.stopped


def test_kill_with_pod_present_derives_transitional(tmp_path: Path) -> None:
    # CT-04: when a pod is force-deleted the env reads in its transitional state (op=stop + pod
    # still in cache until the watch fires → stopping), so the route answers 202.
    h = _harness(tmp_path)
    env = h.service.create(REPO)
    _running(h, env.env_id)  # pod present in cache

    result = h.service.kill(env.env_id)
    assert result.status == EnvStatus.stopping


def test_kill_refused_409_while_deleting(tmp_path: Path) -> None:
    # CT-04: a kill must not fight a teardown — mirror stop's delete guard (op=delete → 409).
    h = _harness(tmp_path)
    env = h.service.create(REPO)
    h.meta.set_op(env.env_id, EnvOp.delete)

    with pytest.raises(ProblemException) as exc:
        h.service.kill(env.env_id)
    assert exc.value.problem.status == 409
    assert exc.value.problem.type == "conflict"


def test_kill_unknown_env_is_404(tmp_path: Path) -> None:
    # CT-04: an unknown env → 404.
    h = _harness(tmp_path)
    with pytest.raises(ProblemException) as exc:
        h.service.kill("nope-000000")
    assert exc.value.problem.status == 404


def test_start_reuses_token_against_existing_pod(tmp_path: Path) -> None:
    # RD-1 / CT-A8 (D128): a re-drive against a present Secret REUSES the control token (no
    # rotation), and the pod is KEPT via the AlreadyExists no-op (not recreated) — so a kept pod's
    # secretKeyRef stays valid (R-002). This is the clean-rename of the old rotate-token test.
    h = _harness(tmp_path)
    env = h.service.create(REPO)
    first_token = h.core.secrets[f"{env.env_id}-control"].data["controlToken"]
    h.meta.set_op(env.env_id, EnvOp.stop)  # simulate a stopped env

    result = h.service.start(env.env_id)

    assert h.meta.read(env.env_id).op == EnvOp.start
    assert result.status == EnvStatus.starting
    second_token = h.core.secrets[f"{env.env_id}-control"].data["controlToken"]
    assert second_token == first_token  # reused control token on re-drive (no rotation, D128)
    assert env.env_id in h.core.pods_named  # kept via the AlreadyExists no-op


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


# --- restart (slice 152, R1) -----------------------------------------------------------


def _running_env(
    tmp_path: Path, *, manifest: Any = None, core: FakeCoreV1 | None = None
) -> tuple[Harness, str]:
    """Create an env whose primary checkout carries ``manifest`` and place a ready pod in the
    cache, so it derives ``running`` — restart's one precondition."""
    h = _harness(tmp_path, git=WritingGit(manifest or {"cwd": "DesignAssistant"}), core=core)
    env = h.service.create(REPO)
    _running(h, env.env_id)
    assert h.store.get(env.env_id).status == EnvStatus.running
    return h, env.env_id


def _on_disk(h: Harness, env_id: str, manifest: Any) -> None:
    """Rewrite the env's primary ``.kubecoder/config.yaml`` — the edit a dev makes in their pod,
    which restart is the way to apply."""
    _write_manifest(h.meta.env_dir(env_id) / "work" / "DesignAssistant", manifest)


def _refuse_admission(h: Harness, *, after: int) -> None:
    """Make ``check_admission`` raise from its ``after``-th call onward (0 = the first).

    ``after=1`` is the #428 race in isolation: restart's own pre-check passes, and ``start``'s
    re-check — the one that runs with the pod already gone — is what refuses."""
    calls = {"n": 0}
    real = h.service._capacity.check_admission

    def gated(**kwargs: Any) -> None:
        n = calls["n"]
        calls["n"] += 1
        if n >= after:
            raise ProblemException(
                409, ProblemType.admission_blocked, "node srvk8s4 is at its environment limit"
            )
        real(**kwargs)

    h.service._capacity.check_admission = gated  # type: ignore[method-assign]


def test_restart_stops_then_starts_a_running_env(tmp_path: Path) -> None:
    # R1 steps 4-5: the existing stop→start composite (never a raw pod delete), answering the
    # pre-bring-up `starting` snapshot exactly as /start does.
    h, env_id = _running_env(tmp_path)

    result = h.service.restart(env_id)

    assert ("pod", env_id) in h.core.deleted
    assert env_id in h.core.pods_named  # the bring-up ran inline and recreated it
    assert h.meta.read(env_id).op == EnvOp.start
    # The snapshot `start` hands back, taken before the async recompose — restart's 202 body. It
    # reads `running`, not `starting`: the old pod is only BEING deleted, and a terminating pod is
    # a present one to derive_status. Every client renders this body, so it is pinned.
    assert result.env_id == env_id
    assert result.status == EnvStatus.running


def test_restart_survives_a_pod_that_lingers_terminating(tmp_path: Path) -> None:
    # Slice 006 LV-01 / #67, now on restart's back: the stop's delete leaves the pod Terminating,
    # so the inline start's create_pod hits the being-deleted 409 first, polls until it clears and
    # recreates. Under restart-always this is the path EVERY applied config edit takes.
    h, env_id = _running_env(tmp_path, core=FakeCoreV1(linger_delete_polls=2))

    h.service.restart(env_id)

    assert ("pod", env_id) in h.core.deleted  # deleted, then it lingered…
    assert env_id in h.core.pods_named  # …and the retry recreated it once the linger cleared
    assert _recorded(h, env_id) is None  # no 409 escaped the bring-up into an `error`


def test_restart_applies_an_edited_config(tmp_path: Path) -> None:
    # The whole point of the verb: the pod that comes back is composed from the file as it is on
    # disk NOW, not from whatever the running pod was composed from.
    h, env_id = _running_env(tmp_path)
    _on_disk(
        h,
        env_id,
        {"cwd": "DesignAssistant", "ports": [{"name": "web", "port": 5000, "type": "http"}]},
    )

    h.service.restart(env_id)

    ports = h.core.services_named[env_id]["spec"]["ports"]
    assert any(p["port"] == 5000 for p in ports)


def test_restart_refuses_a_stopped_env(tmp_path: Path) -> None:
    # R1 step 1: running envs only. A stopped env has no pod to recreate — Start is its verb.
    h, env_id = _stopped_env(tmp_path)

    with pytest.raises(ProblemException) as exc:
        h.service.restart(env_id)

    assert exc.value.problem.status == 409
    assert exc.value.problem.type == ProblemType.conflict
    assert ("pod", env_id) not in h.core.deleted


def test_restart_refuses_an_unknown_env(tmp_path: Path) -> None:
    h = _harness(tmp_path)

    with pytest.raises(ProblemException) as exc:
        h.service.restart("ghost-abcdef")

    assert exc.value.problem.status == 404


def test_restart_refuses_an_invalid_config_with_the_composition_error(tmp_path: Path) -> None:
    # R12's dev-recovery story, and the reason the validation is hoisted ahead of the stop: the
    # refusal names the fault and the OLD POD IS STILL THERE to fix it from.
    h, env_id = _running_env(tmp_path)
    _on_disk(h, env_id, "cwd: DesignAssistant\nports: [{name: web, port: not-a-number}]\n")

    with pytest.raises(ProblemException) as exc:
        h.service.restart(env_id)

    assert exc.value.problem.status == 422
    assert exc.value.problem.type == ProblemType.validation_error
    # The title carries no blame (slice 158, R7): the same one wraps a catalog miss the operator's
    # file cannot cause, so it names neither file nor catalog and leaves the fault to the detail.
    assert exc.value.problem.title == _CONFIG_REFUSED_TITLE
    assert "config.yaml" not in exc.value.problem.title
    assert "port" in exc.value.problem.detail
    assert ("pod", env_id) not in h.core.deleted
    assert h.meta.read(env_id).op == EnvOp.create  # untouched — no lifecycle op ran


@pytest.mark.parametrize(
    ("key", "value", "needle"),
    [
        ("profile", "ghost-profile", "ghost-profile"),
        ("services", ["ghost-service"], "ghost-service"),
        ("secrets", {"OPENAI_API_KEY": "ghost-key"}, "ghost-key"),
        ("secretFiles", ["ghost-file-key"], "ghost-file-key"),
        ("tools", [{"use": "ghost-toolchain"}], "ghost-toolchain"),
    ],
)
def test_restart_refuses_a_dangling_catalog_name_before_the_stop(
    tmp_path: Path, key: str, value: Any, needle: str
) -> None:
    # Slice 153's OTHER destination (R2): on a RUNNING env the same fault is refuse-before-stop, not
    # recovery. The env keeps everything it is running with — pod, Services, repos and its issue
    # list — and the dev fixes the file from inside the environment the refusal preserved. Driven
    # over every manifest-authored name because "one refusal class for all of them" is the
    # ruling, and it reaches this seam through a completely different code path from bring-up's.
    running = {"cwd": "DesignAssistant", "ports": [{"name": "web", "port": 5000, "type": "http"}]}
    h, env_id = _running_env(tmp_path, manifest=running)
    clones_before = len(h.service._git.clones)
    _on_disk(h, env_id, {**running, key: value})

    with pytest.raises(ProblemException) as exc:
        h.service.restart(env_id)

    assert exc.value.problem.status == 422
    assert exc.value.problem.type == ProblemType.validation_error
    assert exc.value.problem.title == _CONFIG_REFUSED_TITLE
    assert needle in exc.value.problem.detail
    # Nothing moved: the pod is the one it was running, the Service still stands, no clone ran, and
    # the refusal filed nothing on the issue list — restart composes a CANDIDATE and applies none of
    # it.
    assert ("pod", env_id) not in h.core.deleted
    assert env_id in h.core.services_named
    assert len(h.service._git.clones) == clones_before
    meta = h.meta.read(env_id)
    assert meta is not None
    assert meta.issues == [] and meta.mode is EnvMode.normal
    assert meta.op == EnvOp.create  # untouched — no lifecycle op ran


def test_restart_refuses_a_deleted_config_rather_than_degrading(tmp_path: Path) -> None:
    # The deleted-under-a-running-env case does NOT fall back to D060's default manifest: doing so
    # would silently strip a running env's repos, services and tools. Bring-up refuses it into
    # recovery instead; nothing on any path degrades around it.
    h, env_id = _running_env(tmp_path)
    (h.meta.env_dir(env_id) / "work" / "DesignAssistant" / ".kubecoder" / "config.yaml").unlink()

    with pytest.raises(ProblemException) as exc:
        h.service.restart(env_id)

    assert exc.value.problem.status == 422
    assert ".kubecoder/config.yaml" in exc.value.problem.title
    # The detail is operator prose, never the controller's absolute on-disk path.
    assert str(h.meta.env_dir(env_id)) not in exc.value.problem.detail
    assert ("pod", env_id) not in h.core.deleted


def test_restart_refuses_an_unreadable_catalog_with_503(tmp_path: Path) -> None:
    # The catalog fault is an UPSTREAM failure, not unprocessable input — a 422 would send the dev
    # to fix a file that is fine. The pod survives this refusal too.
    h, env_id = _running_env(tmp_path)
    h.core.secrets.pop(CATALOG_SECRET_NAME)

    with pytest.raises(ProblemException) as exc:
        h.service.restart(env_id)

    assert exc.value.problem.status == 503
    assert exc.value.problem.type == ProblemType.secret_catalog_unavailable
    assert "config.yaml" not in exc.value.problem.title
    assert ("pod", env_id) not in h.core.deleted


# --- the manifest check: restart's composition check on a text the caller sends (slice 253) ---


def _everything_the_env_holds(h: Harness, env_id: str) -> dict[str, Any]:
    """What a check must leave alone: every file under the env's folder, its record, and the
    cluster objects and deletions the fake API server holds."""
    root = h.meta.env_dir(env_id)
    return {
        "files": {
            str(path.relative_to(root)): path.read_bytes()
            for path in sorted(root.rglob("*"))
            if path.is_file()
        },
        "meta": h.meta.read(env_id),
        "deleted": list(h.core.deleted),
        "pods": sorted(h.core.pods_named),
        "services": sorted(h.core.services_named),
        "config_maps": sorted(h.core.config_maps),
        "secrets": sorted(h.core.secrets),
    }


_VALID_TEXT = "cwd: DesignAssistant\nports: [{name: web, port: 5000, type: http}]\n"

# One file per refusal class restart has: a file that is no YAML, one the manifest model refuses,
# a name the catalog does not hold, and a fault only composition sees.
_REFUSED_TEXTS = [
    "cwd: [unclosed\n",
    "cwd: DesignAssistant\nports: [{name: web, port: not-a-number}]\n",
    "cwd: DesignAssistant\nprofile: ghost-profile\n",
    "cwd: DesignAssistant\nservices: [ghost-service]\n",
    "cwd: DesignAssistant\nsecrets: {OPENAI_API_KEY: ghost-key}\n",
    "cwd: DesignAssistant\ntools: [{use: ghost-toolchain}]\n",
    "cwd: DesignAssistant\ntools:\n"
    "  - {name: dev, image: 'registry:5000/tool:1', resources: {limits: {memory: 1Gi}}}\n",
]


@pytest.mark.parametrize("text", _REFUSED_TEXTS)
def test_the_manifest_check_refuses_a_file_exactly_as_restart_does(
    tmp_path: Path, text: str
) -> None:
    h, env_id = _running_env(tmp_path)
    _on_disk(h, env_id, text)
    with pytest.raises(ProblemException) as restarted:
        h.service.restart(env_id)

    with pytest.raises(ProblemException) as checked:
        h.service.check_manifest(env_id, REPO, text)

    assert checked.value.problem.status == 422
    assert checked.value.problem == restarted.value.problem


def test_the_manifest_check_passes_a_file_restart_accepts(tmp_path: Path) -> None:
    h, env_id = _running_env(tmp_path)

    h.service.check_manifest(env_id, REPO, _VALID_TEXT)

    _on_disk(h, env_id, _VALID_TEXT)
    h.service.restart(env_id)
    assert ("pod", env_id) in h.core.deleted  # restart took the same file


@pytest.mark.parametrize("text", [_VALID_TEXT, _REFUSED_TEXTS[1]])
def test_the_manifest_check_restarts_and_writes_nothing(tmp_path: Path, text: str) -> None:
    h, env_id = _running_env(tmp_path)
    before = _everything_the_env_holds(h, env_id)

    try:
        h.service.check_manifest(env_id, REPO, text)
    except ProblemException:
        pass

    assert _everything_the_env_holds(h, env_id) == before
    assert h.store.get(env_id).status == EnvStatus.running


def test_the_manifest_check_judges_the_text_it_is_sent_not_the_envs_checkout(
    tmp_path: Path,
) -> None:
    h, env_id = _running_env(tmp_path)

    _on_disk(h, env_id, _REFUSED_TEXTS[1])
    h.service.check_manifest(env_id, REPO, _VALID_TEXT)

    _on_disk(h, env_id, _VALID_TEXT)
    with pytest.raises(ProblemException) as exc:
        h.service.check_manifest(env_id, REPO, _REFUSED_TEXTS[1])
    assert "port" in exc.value.problem.detail


def test_the_manifest_check_composes_as_the_repo_it_is_given(tmp_path: Path) -> None:
    # The same text composes as one repo's manifest and not as another's: an extra repo may not
    # land in the primary repo's checkout directory, and which directory that is comes from the
    # repo the check is asked for, not from the env's own.
    h, env_id = _running_env(tmp_path)
    text = "repos: [{url: 'https://github.com/pvginkel/Specs.git', path: Specs}]\n"

    h.service.check_manifest(env_id, REPO, text)

    with pytest.raises(ProblemException) as exc:
        h.service.check_manifest(env_id, "pvginkel/Specs", text)
    assert exc.value.problem.status == 422
    assert exc.value.problem.title == _CONFIG_REFUSED_TITLE
    assert "'pvginkel/Specs'" in exc.value.problem.detail


def test_the_manifest_check_does_not_need_a_running_env(tmp_path: Path) -> None:
    # Restart's 409 is about the pod it would recreate; the check recreates none.
    h = _harness(tmp_path, git=WritingGit({"cwd": "DesignAssistant"}))
    env_id = h.service.create(REPO).env_id
    h.service.stop(env_id)
    assert h.store.get(env_id).status == EnvStatus.stopped

    h.service.check_manifest(env_id, REPO, _VALID_TEXT)

    with pytest.raises(ProblemException) as exc:
        h.service.check_manifest(env_id, REPO, _REFUSED_TEXTS[2])
    assert exc.value.problem.status == 422


def test_the_manifest_check_refuses_an_unreadable_catalog_with_503(tmp_path: Path) -> None:
    h, env_id = _running_env(tmp_path)
    h.core.secrets.pop(CATALOG_SECRET_NAME)

    with pytest.raises(ProblemException) as exc:
        h.service.check_manifest(env_id, REPO, _VALID_TEXT)

    assert exc.value.problem.status == 503
    assert exc.value.problem.type == ProblemType.secret_catalog_unavailable


def test_the_manifest_check_refuses_an_unknown_env(tmp_path: Path) -> None:
    h = _harness(tmp_path)

    with pytest.raises(ProblemException) as exc:
        h.service.check_manifest("ghost-abcdef", REPO, _VALID_TEXT)

    assert exc.value.problem.status == 404


@pytest.mark.parametrize("repo", ["DesignAssistant", "pvginkel/", "/DesignAssistant", "a/b/c", ""])
def test_the_manifest_check_refuses_a_repo_that_is_no_owner_and_name(
    tmp_path: Path, repo: str
) -> None:
    h, env_id = _running_env(tmp_path)

    with pytest.raises(ProblemException) as exc:
        h.service.check_manifest(env_id, repo, _VALID_TEXT)

    assert exc.value.problem.status == 422
    assert "owner/Name" in exc.value.problem.title


def test_restart_pre_checks_admission_before_the_stop(tmp_path: Path) -> None:
    # R1 step 3 / card #428. `start` has always re-checked admission, but it ran AFTER the
    # tear-down, so a refusal left the env with no pod. Hoisting the same check ahead of the stop
    # is the fix: refused, and the pod is untouched.
    h, env_id = _running_env(tmp_path)
    for i in range(2):  # fill srvk8s4 to its cap of 2 with OTHER running envs
        other = f"pvginkel-y{i}-bbbbbb"
        h.meta.write(new_metadata(other, REPO, EnvOp.create))
        h.cache.set_pod(other, LivePod(phase="Running", ready=True, node_name="srvk8s4"))

    with pytest.raises(ProblemException) as exc:
        h.service.restart(env_id)

    assert exc.value.problem.status == 409
    assert exc.value.problem.type == ProblemType.admission_blocked
    assert ("pod", env_id) not in h.core.deleted


def test_a_start_refused_after_the_stop_is_recorded_as_an_error(tmp_path: Path) -> None:
    # #428's residual race, which the pre-check narrows but cannot close: admission is taken
    # between restart's own check and `start`'s. The pod is gone by then, so the failure is
    # RECORDED under a bring-up op — `derive_status` reads a recorded error only under one, so an
    # error left under `op=stop` would be invisible and the env would read a silent `stopped`.
    h, env_id = _running_env(tmp_path)
    _refuse_admission(h, after=1)

    with pytest.raises(ProblemException) as exc:
        h.service.restart(env_id)

    assert exc.value.problem.status == 409  # the caller learns the restart did not happen
    assert ("pod", env_id) in h.core.deleted
    assert h.meta.read(env_id).op == EnvOp.start
    recorded = _recorded(h, env_id)
    assert recorded is not None
    assert "could not be restarted" in recorded.title
    assert "environment limit" in recorded.detail  # the refusal's own cause rides the prose
    h.cache.set_pod(env_id, None)  # the watch catches up with the pod the stop removed
    assert h.store.get(env_id).status == EnvStatus.error  # NOT a silent `stopped`


def test_a_start_refused_by_an_internal_fault_puts_no_exception_text_on_the_card(
    tmp_path: Path,
) -> None:
    # #532/#268, the other half of the arm above. The refusal the test above records is a
    # ProblemException — prose this controller wrote — and it still rides the card. An internal
    # fault is the class that leaked: its `str` is an implementation sentence naming nothing to act
    # on, so it contributes no words of its own and the actionable instruction behind it survives.
    h, env_id = _running_env(tmp_path)

    def boom(_env_id: str) -> None:
        raise RuntimeError("connection pool exhausted at /var/lib/kubecoder/envs")

    h.service.start = boom  # type: ignore[method-assign]

    with pytest.raises(RuntimeError):
        h.service.restart(env_id)

    detail = _recorded(h, env_id).detail
    assert CAUSE_UNKNOWN in detail
    assert "connection pool" not in detail and "/var/lib" not in detail
    assert "Start it once the cause is cleared" in detail  # the instruction is not pushed out


def test_a_refused_restart_leaves_the_issue_list_alone(tmp_path: Path) -> None:
    # A refusal mutates NOTHING — the issue list included. `start` clears the list at its entry
    # point, so a restart that reached `start` would drop whatever the env was carrying; every
    # refusal above lands before it.
    h, env_id = _running_env(tmp_path)
    h.meta.append_issue(env_id, WARN)
    h.core.secrets.pop(CATALOG_SECRET_NAME)

    with pytest.raises(ProblemException):
        h.service.restart(env_id)

    assert h.meta.read(env_id).issues == [WARN]


def test_a_failed_record_still_answers_the_refusal(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    # The record runs on a REQUEST path with no backstop above it. A store that refuses the write
    # must not cost the caller the 409 — the only thing that says the restart did not happen — and
    # must not take the line reporting the wreckage with it.
    h, env_id = _running_env(tmp_path)
    _refuse_admission(h, after=1)

    def boom(*_args: Any, **_kwargs: Any) -> None:
        raise OSError("the share is refusing writes")

    h.meta.append_issue = boom  # type: ignore[method-assign]

    with caplog.at_level(logging.ERROR, logger="kubecoder_controller.environment_service"):
        with pytest.raises(ProblemException) as exc:
            h.service.restart(env_id)

    assert exc.value.problem.status == 409  # the refusal, not a 500 that explains nothing
    assert exc.value.problem.type == ProblemType.admission_blocked
    assert "could not be recorded" in caplog.text  # …and the env's state is said out loud


def test_a_failed_event_does_not_mask_the_recorded_refusal(tmp_path: Path) -> None:
    # The same rule one step later, driven at the seam: by the reconcile the failure IS recorded
    # and the env already derives `error`, so a raising event sink is a missing EVENT — never a
    # reason to hand the caller a 500 instead of its refusal.
    h, env_id = _running_env(tmp_path)

    def boom(*_args: Any, **_kwargs: Any) -> None:
        raise RuntimeError("the event sink is down")

    h.service._reconciler.reconcile = boom  # type: ignore[method-assign]

    h.service._record_start_refused(env_id, "node srvk8s4 is at its environment limit")

    assert h.meta.read(env_id).op == EnvOp.start
    assert "could not be restarted" in _recorded(h, env_id).title


# --- restart is the way out of recovery mode (slice 151, R13) --------------------------
# THE JOURNEY 151 PROMISED, re-proved against the verb that replaced full-sync: a dev connected to
# a recovery env fixes `.kubecoder/config.yaml` and re-enters normal mode WITHOUT leaving the
# environment. `restart` is now the only pod-producing verb the in-pod principal holds (auth.py),
# and these drive it against a FLOOR pod — a shape no other restart test above builds.


def _recovery_env(tmp_path: Path) -> tuple[Harness, str]:
    """A **running** recovery-mode env: the bring-up refused the file on disk and landed the
    constant floor pod, which is the pod the dev is connected to when they fix it."""
    h = _harness(tmp_path, git=WritingGit("this: [is not: valid"))
    env_id = h.service.create(REPO).env_id
    assert h.meta.read(env_id).mode is EnvMode.recovery
    _running(h, env_id)
    return h, env_id


def test_a_fixed_file_restarts_a_recovery_env_back_to_normal(tmp_path: Path) -> None:
    # The floor pod is replaced by one composed from the dev's own manifest and the env leaves
    # recovery — the only exit there is.
    h, env_id = _recovery_env(tmp_path)
    _on_disk(
        h,
        env_id,
        {"cwd": "DesignAssistant", "ports": [{"name": "web", "port": 5000, "type": "http"}]},
    )

    h.service.restart(env_id)

    assert ("pod", env_id) in h.core.deleted  # the floor pod went…
    assert env_id in h.core.pods_named  # …and the manifest's pod came up in its place
    meta = h.meta.read(env_id)
    assert meta.mode is EnvMode.normal
    assert meta.recovery_refusal is None  # the refusal goes with the mode it explained
    assert [p.port for p in h.store.get(env_id).ports] == [5000]  # what they declared is in effect


def test_a_still_broken_file_is_refused_with_the_floor_pod_left_running(tmp_path: Path) -> None:
    # The other side of the same journey: a second bad edit is refused BEFORE anything is torn
    # down, so the environment the dev is working inside stays up and the refusal reaches them
    # where they are. A re-refusal is exactly where "never leaves you without a pod" would break.
    h, env_id = _recovery_env(tmp_path)
    _on_disk(h, env_id, "still: [not valid")

    with pytest.raises(ProblemException) as exc:
        h.service.restart(env_id)

    assert exc.value.problem.status == 422
    assert exc.value.problem.title == _CONFIG_REFUSED_TITLE
    assert ("pod", env_id) not in h.core.deleted  # the floor pod is untouched…
    assert env_id in h.core.pods_named
    assert h.meta.read(env_id).mode is EnvMode.recovery  # …and the env is still declared recovery


# --- reset (slice 030, CT-06/07/08/09) -------------------------------------------------


def _stopped_env(
    tmp_path: Path,
    *,
    git: Any = None,
    overrides: dict[str, Any] | None = None,
    reclaim: Any = None,
) -> tuple[Harness, str]:
    """Create an env then mark it stopped (op=stop, no pod in cache → derives ``stopped``)."""
    h = _harness(
        tmp_path,
        git=git or WritingGit({"cwd": "DesignAssistant"}),
        overrides=overrides,
        reclaim=reclaim,
    )
    env = h.service.create(REPO)
    h.meta.set_op(env.env_id, EnvOp.stop)  # no pod in cache → stopped
    assert h.store.get(env.env_id).status == EnvStatus.stopped
    return h, env.env_id


def test_reset_rebuilds_work_same_env_id(tmp_path: Path) -> None:
    # TS-04-01 (CT-06): reset on a stopped env demonstrates the wipe->re-clone causal chain on
    # disk (the REAL StorageManager.reset_env runs — NOT mocked). Seed a sentinel under work/
    # before reset; after reset the sentinel is GONE (the wipe ran on disk) AND the primary
    # checkout/manifest was re-created in work/ (the re-clone ran). Same env-id, op=start,
    # naming.new_env_id never called, objects re-applied, snapshot starting.
    git = WritingGit({"cwd": "DesignAssistant"})
    h, env_id = _stopped_env(tmp_path, git=git)
    work = h.meta.env_dir(env_id) / "work"
    manifest_file = work / "DesignAssistant" / ".kubecoder" / "config.yaml"
    assert manifest_file.is_file()  # the create clone wrote the manifest

    # Seed a sentinel under work/ that only a real wipe removes.
    sentinel = work / "leftover.txt"
    sentinel.write_text("stale", encoding="utf-8")
    # Make the re-clone re-write the manifest into the freshly-wiped dest (WritingGit only writes
    # on its first clone — flip it so the reset's clone proves the re-clone by re-materialising
    # the manifest in the wiped tree, not relying on the default-manifest drop).
    git._first = True

    spy_calls: list[str] = []
    original_new_env_id = naming.new_env_id

    def spy_new_env_id(repo: str) -> str:
        spy_calls.append(repo)
        return original_new_env_id(repo)

    naming.new_env_id = spy_new_env_id  # type: ignore[assignment]
    try:
        result = h.service.reset(env_id)
    finally:
        naming.new_env_id = original_new_env_id  # type: ignore[assignment]

    assert result.env_id == env_id  # same env-id before/after
    assert result.status == EnvStatus.starting  # snapshot reads starting (no pod yet)
    assert spy_calls == []  # reset NEVER mints a new env-id
    assert not sentinel.exists()  # the wipe removed the sentinel (the real reset_env ran)
    assert manifest_file.is_file()  # the wiped checkout/manifest was re-created (the re-clone ran)
    assert h.meta.read(env_id).op == EnvOp.start  # reuses the start op marker
    # the per-env objects were re-applied through the shared bring-up
    assert f"{env_id}-env" in h.core.config_maps
    assert f"{env_id}-control" in h.core.secrets
    assert env_id in h.core.pods_named


def test_reset_preserves_metadata_and_the_shared_home(tmp_path: Path) -> None:
    # TS-04-02 (CT-07): metadata.json (durable identity) survives the wipe and the SHARED home at
    # <zfs>/system/home — a different tree from the env's own home/ overlays, which the reset does
    # discard (below) — is untouched.
    h, env_id = _stopped_env(tmp_path)
    meta_before = h.meta.read(env_id)
    home_file = tmp_path / "system" / "home" / ".claude.json"
    home_file.parent.mkdir(parents=True, exist_ok=True)
    home_file.write_text("creds", encoding="utf-8")

    h.service.reset(env_id)

    meta_after = h.meta.read(env_id)
    assert meta_after is not None
    assert meta_after.env_id == env_id and meta_after.repo == meta_before.repo
    assert h.meta.metadata_path(env_id).is_file()  # the sibling metadata.json survived the wipe
    assert home_file.read_text(encoding="utf-8") == "creds"  # the shared home is untouched


def test_reset_bringup_wipes_state_dir(tmp_path: Path) -> None:
    # TS-08-02 (CT-08): reset() -> _bring_up(reset=True) calls reset_env BEFORE the recreating
    # ensure_env, so a prior file under <env-id>/state is gone and the dir is recreated fresh
    # (the REAL StorageManager runs on disk — not mocked).
    h, env_id = _stopped_env(tmp_path)
    state = h.meta.env_dir(env_id) / "state"
    state.mkdir(parents=True, exist_ok=True)
    (state / "worker.db").write_text("priv", encoding="utf-8")

    h.service.reset(env_id)

    assert state.is_dir()  # recreated by the post-wipe ensure_env
    assert not (state / "worker.db").exists()  # the reset wiped the prior contents


def test_reset_discards_home_overlays_and_sidecar_data(tmp_path: Path) -> None:
    # #84: a reset is a clean re-provision — the per-env persistent home overlays and the sidecar
    # data folders are exactly what it discards, and the bring-up that follows does not bring them
    # back (only what the freshly-read manifest declares). The REAL StorageManager runs on disk.
    h, env_id = _stopped_env(tmp_path)
    env_dir = h.meta.env_dir(env_id)
    (env_dir / "home" / ".cache").mkdir(parents=True, exist_ok=True)
    (env_dir / "home" / ".cache" / "blob").write_text("cached", encoding="utf-8")
    (env_dir / "sidecars" / "postgres").mkdir(parents=True, exist_ok=True)
    (env_dir / "sidecars" / "postgres" / "data").write_text("pg", encoding="utf-8")

    h.service.reset(env_id)

    cache = env_dir / "home" / ".cache"
    assert list(cache.iterdir()) == []  # a still-declared overlay comes back EMPTY, not preserved
    assert not (env_dir / "sidecars" / "postgres").exists()  # no such service → not re-provisioned
    assert h.meta.metadata_path(env_id).is_file()  # the identity stayed


def test_create_and_restart_preserve_state_dir(tmp_path: Path) -> None:
    # TS-08-03 (CT-08): a create provisions <env-id>/state, and a non-reset (start) bring-up
    # preserves it and its contents (create-once never wipes a present dir).
    h = _harness(tmp_path, git=WritingGit({"cwd": "DesignAssistant"}))
    env = h.service.create(REPO)
    env_id = env.env_id
    state = h.meta.env_dir(env_id) / "state"
    assert state.is_dir()  # create provisioned it
    (state / "worker.db").write_text("priv", encoding="utf-8")

    # A start (non-reset) bring-up re-runs ensure_env, which must preserve the existing state dir.
    h.meta.set_op(env_id, EnvOp.stop)  # stop so a start is legal
    h.core.pods_named.pop(env_id, None)
    h.service.start(env_id)

    assert state.is_dir()
    assert (state / "worker.db").read_text(encoding="utf-8") == "priv"  # preserved across restart


@pytest.mark.parametrize(
    ("setup", "expected_status"),
    [
        ("running", 409),
        ("provisioning", 409),
        ("starting", 409),
        ("stopping", 409),
        ("deleting", 409),
        ("error", 409),
        ("unknown", 404),
    ],
)
def test_reset_refused_unless_stopped(tmp_path: Path, setup: str, expected_status: int) -> None:
    # TS-04-03 (CT-09): STRICT allowlist — every non-stopped status → 409 (incl. error, running,
    # deleting; reset does NOT carry over /start's running->200 / deleting-special-case
    # early-returns), an unknown env → 404. The stopped case succeeds (covered separately).
    h = _harness(tmp_path)
    if setup == "unknown":
        with pytest.raises(ProblemException) as exc:
            h.service.reset("ghost-000000")
        assert exc.value.problem.status == 404
        return

    env = h.service.create(REPO)
    env_id = env.env_id
    if setup == "running":
        _running(h, env_id)  # op=create + ready pod → running
    elif setup == "provisioning":
        pass  # op=create + no pod → provisioning
    elif setup == "starting":
        h.meta.set_op(env_id, EnvOp.start)  # op=start + no pod → starting
    elif setup == "stopping":
        h.meta.set_op(env_id, EnvOp.stop)
        _running(h, env_id)  # op=stop + pod present → stopping
    elif setup == "deleting":
        h.meta.set_op(env_id, EnvOp.delete)  # op=delete → deleting
    elif setup == "error":
        from datetime import UTC, datetime

        from kubecoder_contracts import EnvIssue, IssueSeverity

        h.meta.append_issue(
            env_id,
            EnvIssue(
                severity=IssueSeverity.error,
                title="boom",
                detail=None,
                time=datetime.now(UTC),
            ),
        )  # op=create + errored + no pod → error

    with pytest.raises(ProblemException) as exc:
        h.service.reset(env_id)
    assert exc.value.problem.status == expected_status
    assert exc.value.problem.type == "conflict"


def test_reset_stopped_succeeds(tmp_path: Path) -> None:
    # TS-04-03 stopped half: a stopped env resets without raising and returns the Environment.
    h, env_id = _stopped_env(tmp_path)
    result = h.service.reset(env_id)
    assert result.env_id == env_id
    assert result.status == EnvStatus.starting


def test_reset_blocked_when_node_at_cap(tmp_path: Path) -> None:
    # TS-04-05 (M1/REQ-09a): reset on a STOPPED env when the node is already at its cap is refused
    # by the same admission gate /start applies — mirrors test_create_blocked_when_node_at_cap.
    h, env_id = _stopped_env(tmp_path)
    # The create bring-up left a pod recorded; clear it so a re-applied pod would be observable.
    h.core.pods_named.pop(env_id, None)
    # SAMPLE_CONFIG caps srvk8s4 at 2; fill it with two admission-counting (running) envs.
    for i in range(2):
        other = f"pvginkel-z{i}-cccccc"
        h.meta.write(new_metadata(other, REPO, EnvOp.create))
        h.cache.set_pod(other, LivePod(phase="Running", ready=True, node_name="srvk8s4"))

    with pytest.raises(ProblemException) as exc:
        h.service.reset(env_id)
    assert exc.value.problem.status == 409
    assert exc.value.problem.type == "admission-blocked"
    assert env_id not in h.core.pods_named  # no bring-up scheduled (no pod re-applied)
    assert h.meta.read(env_id).op == EnvOp.stop  # op never advanced past the gate


# --- slice 240: a scheduled timer run's start on an overflow slot --------------------------

_ONE_OVERFLOW_SLOT = {"timers": {"overflowSlots": 1}}


def _fill(h: Harness, count: int) -> list[str]:
    """``count`` other running envs on srvk8s4 (SAMPLE_CONFIG caps it at 2)."""
    others = [f"pvginkel-o{i}-dddddd" for i in range(count)]
    for other in others:
        h.meta.write(new_metadata(other, REPO, EnvOp.create))
        h.cache.set_pod(other, LivePod(phase="Running", ready=True, node_name="srvk8s4"))
    return others


def _lease(h: Harness, env_id: str) -> str | None:
    return h.core.pods_named[env_id]["metadata"]["annotations"].get(OVERFLOW_LEASE_ANNOTATION)


def _leased_start(tmp_path: Path) -> tuple[Harness, str, list[str]]:
    """A stopped env started by a scheduled run at the full node: on the one overflow slot."""
    h, env_id = _stopped_env(tmp_path, overrides=_ONE_OVERFLOW_SLOT)
    h.core.pods_named.pop(env_id, None)
    others = _fill(h, 2)
    h.service.start(env_id, overflow_timer="t-nightly")
    return h, env_id, others


def test_a_scheduled_start_at_the_cap_takes_an_overflow_slot_and_its_pod_carries_the_lease(
    tmp_path: Path,
) -> None:
    # V03 / V08: at the node's cap the allowance admits the start, and the pod names the timer.
    h, env_id, _ = _leased_start(tmp_path)
    assert _lease(h, env_id) == "t-nightly"
    assert "overflow" not in h.meta.env_dir(env_id).joinpath("metadata.json").read_text()


def test_a_scheduled_start_below_the_cap_is_an_ordinary_start(tmp_path: Path) -> None:
    # V02: below the cap the start takes a normal slot, and its pod carries no lease.
    h, env_id = _stopped_env(tmp_path, overrides=_ONE_OVERFLOW_SLOT)
    h.core.pods_named.pop(env_id, None)
    _fill(h, 1)
    h.service.start(env_id, overflow_timer="t-nightly")
    assert _lease(h, env_id) is None


@pytest.mark.parametrize(
    ("overrides", "others"),
    [
        (_ONE_OVERFLOW_SLOT, 3),  # the overflow slot is taken too
        ({}, 2),  # the default overflowSlots 0 admits nothing above the cap (V18)
    ],
)
def test_a_scheduled_start_with_no_overflow_slot_left_is_refused(
    tmp_path: Path, overrides: dict[str, Any], others: int
) -> None:
    h, env_id = _stopped_env(tmp_path, overrides=overrides)
    h.core.pods_named.pop(env_id, None)
    _fill(h, others)
    with pytest.raises(ProblemException) as exc:
        h.service.start(env_id, overflow_timer="t-nightly")
    assert exc.value.problem.type == ProblemType.admission_blocked
    assert env_id not in h.core.pods_named


def test_an_ordinary_start_at_the_cap_takes_no_overflow_slot(tmp_path: Path) -> None:
    # V06: every start not asked by a scheduled run keeps the ordinary gate.
    h, env_id = _stopped_env(tmp_path, overrides=_ONE_OVERFLOW_SLOT)
    h.core.pods_named.pop(env_id, None)
    _fill(h, 2)
    with pytest.raises(ProblemException) as exc:
        h.service.start(env_id)
    assert exc.value.problem.type == ProblemType.admission_blocked


def test_restart_of_a_leased_env_at_the_full_node_is_refused_before_the_pod_is_touched(
    tmp_path: Path,
) -> None:
    # V12 / ruling D1: the explicit restart ignores the lease — the ordinary gate, no allowance.
    h, env_id, _ = _leased_start(tmp_path)
    _running(h, env_id)
    with pytest.raises(ProblemException) as exc:
        h.service.restart(env_id)
    assert exc.value.problem.type == ProblemType.admission_blocked
    assert ("pod", env_id) not in h.core.deleted
    assert _lease(h, env_id) == "t-nightly"


def test_restart_of_a_leased_env_composes_a_pod_with_no_lease(tmp_path: Path) -> None:
    # V08 / V12: the composer builds every pod from scratch, so the replacement inherits nothing.
    h, env_id, others = _leased_start(tmp_path)
    _running(h, env_id)
    h.meta.set_op(others[0], EnvOp.stop)
    h.cache.set_pod(others[0], None)  # a slot frees: the restart is admitted on a normal one
    h.service.restart(env_id)
    assert ("pod", env_id) in h.core.deleted
    assert _lease(h, env_id) is None


# --- slice 246: a capacity-exempt env at a full node ------------------------------------

_EXEMPT = {"cwd": "DesignAssistant", "capabilities": {"capacityExempt": True}}


def test_an_exempt_env_starts_and_resets_at_a_full_node(tmp_path: Path) -> None:
    # V07: srvk8s4 is at its cap of 2 with counted envs, and the exempt env's start and reset are
    # admitted anyway — each ends in a pod.
    for verb in ("start", "reset"):
        h, env_id = _stopped_env(tmp_path / verb, git=WritingGit(_EXEMPT))
        h.core.pods_named.pop(env_id, None)
        _fill(h, 2)
        getattr(h.service, verb)(env_id)
        assert env_id in h.core.pods_named, verb


def test_an_exempt_env_restarts_at_a_full_node(tmp_path: Path) -> None:
    # V07: restart's admission pre-check and its inner start's re-check both admit it.
    h, env_id = _running_env(tmp_path, manifest=_EXEMPT)
    _fill(h, 2)

    h.service.restart(env_id)

    assert ("pod", env_id) in h.core.deleted
    assert env_id in h.core.pods_named
    assert not h.meta.read(env_id).has_error


def test_a_scheduled_start_of_an_exempt_env_takes_no_overflow_slot(tmp_path: Path) -> None:
    # V15: at a node past its cap with the one overflow slot taken too, the scheduled run's start
    # of an exempt env is admitted as an ordinary start — its pod carries no lease.
    h, env_id = _stopped_env(tmp_path, git=WritingGit(_EXEMPT), overrides=_ONE_OVERFLOW_SLOT)
    h.core.pods_named.pop(env_id, None)
    _fill(h, 3)
    h.service.start(env_id, overflow_timer="t-nightly")
    assert _lease(h, env_id) is None


def test_a_create_is_held_to_the_count_though_its_repo_is_exempt(tmp_path: Path) -> None:
    # V09: the gate runs before the clone that would carry the key, so a create counts.
    h = _harness(tmp_path, git=WritingGit(_EXEMPT))
    _fill(h, 2)
    with pytest.raises(ProblemException) as exc:
        h.service.create(REPO)
    assert exc.value.problem.type == ProblemType.admission_blocked


def test_reset_wipe_failure_records_error(tmp_path: Path) -> None:
    # TS-04-04 (CT-06 / A3): reset_env raising inside _bring_up is caught by the error handler →
    # status error, an error entry recorded, env retained. SEPARATE from the on-disk re-clone.
    h, env_id = _stopped_env(tmp_path)

    def boom(_env_id: str) -> None:
        raise OSError("wipe failed")

    h.service._storage.reset_env = boom  # type: ignore[method-assign]

    result = h.service.reset(env_id)

    assert result.status == EnvStatus.starting  # the synchronous snapshot still returns starting
    refreshed = h.store.get(env_id)
    recorded = _recorded(h, env_id)
    assert refreshed is not None
    assert refreshed.status == EnvStatus.error  # the wipe failure was recorded, not raised
    assert recorded is not None
    assert recorded.title == "environment bring-up failed"
    assert h.meta.read(env_id) is not None  # the env is retained for inspection


def test_delete_tears_down_everything_and_publishes_the_departure(tmp_path: Path) -> None:
    h = _harness(tmp_path)
    env = h.service.create(REPO)
    env_dir = h.meta.env_dir(env.env_id)
    assert env_dir.is_dir()

    h.service.delete(env.env_id)

    kinds = {kind for kind, _ in h.core.deleted}
    assert kinds == {"pod", "service", "secret", "config_map"}
    assert not env_dir.exists()  # rm -rf'd the env folder
    # The departure carries the env-id and nothing else: a client of the stream holds the env's
    # last-known state, so its name and repo are facts it already has.
    assert h.fleet.forgotten == [env.env_id]


def test_delete_publishes_deleting_before_the_departure(tmp_path: Path) -> None:
    h = _harness(tmp_path)
    env = h.service.create(REPO)
    _running(h, env.env_id)  # running first, so the delete is a real transition to publish

    h.service.delete(env.env_id)

    assert EnvStatus.deleting in h.fleet.transitions(env.env_id)
    assert h.fleet.forgotten == [env.env_id]
    # …and the departure is the LAST thing that happened for this env: a publish behind it would
    # have re-seeded the hub's change gate.
    assert env.env_id not in h.fleet._last


def test_bring_up_composes_a_pod_that_names_no_service_account(tmp_path: Path) -> None:
    # Slice 125: nothing in the pod asks Kubernetes for exec any more, so no per-env identity is
    # applied and the pod names none — it runs under the namespace default ServiceAccount.
    h = _harness(tmp_path)

    env = h.service.create(REPO)
    env_id = env.env_id

    assert env_id in h.core.pods_named
    assert "serviceAccountName" not in h.core.pods_named[env_id]["spec"]


def test_teardown_of_an_env_whose_objects_are_absent_is_404_tolerant(tmp_path: Path) -> None:
    # CT-07: a teardown of an env whose per-env objects were never created (deletes hit 404) still
    # succeeds and publishes the departure — the deletes are tolerant.
    h = _harness(tmp_path)
    h.meta.write(new_metadata("pvginkel-ghost-aaaaaa", REPO, EnvOp.create))

    h.service.delete("pvginkel-ghost-aaaaaa")

    assert h.fleet.forgotten == ["pvginkel-ghost-aaaaaa"]  # no raise despite the absent objects


def test_delete_unknown_env_is_404(tmp_path: Path) -> None:
    h = _harness(tmp_path)
    with pytest.raises(ProblemException) as exc:
        h.service.delete("missing-000000")
    assert exc.value.problem.status == 404


# --- operator-Retry idempotency end-to-end (slice 023, CT-03/07/08/09) -----------------


def _service_with_identity(env_id: str, lb_ip: str, cluster_ip: str) -> dict[str, Any]:
    """A previously-applied env Service carrying an allocated clusterIP + LB ingress and an
    OLD/stale port set, as the cluster would hold it before a restart reconcile."""
    return {
        "metadata": {"name": env_id},
        "spec": {
            "type": "LoadBalancer",
            "clusterIP": cluster_ip,
            "clusterIPs": [cluster_ip],
            "ports": [{"name": "stale", "port": 1, "targetPort": 1, "protocol": "TCP"}],
        },
        "status": {"loadBalancer": {"ingress": [{"ip": lb_ip}]}},
    }


def test_retry_redrive_reconciles_service_preserving_lb_ip(tmp_path: Path) -> None:
    # TS-07-01: an env whose objects already exist (the recovered-error / operator-Retry shape).
    # Re-driving _bring_up via start() must not raise and must not land back in error; the
    # Service ports reconcile to the composed set and the LB IP / clusterIP are preserved.
    manifest = {"cwd": "DesignAssistant", "ports": [{"name": "web", "port": 5000, "type": "http"}]}
    git = WritingGit(manifest)
    h = _harness(tmp_path, git=git)

    env = h.service.create(REPO)
    env_id = env.env_id
    # Pre-seed the env Service with an allocated identity + stale ports (the create already
    # applied one with the composed ports; overwrite it to model the pre-restart cluster shape).
    h.core.services_named[env_id] = _service_with_identity(env_id, "10.2.1.50", "10.96.0.9")
    h.meta.set_op(env_id, EnvOp.stop)  # so start() proceeds (not running)

    result = h.service.start(env_id)

    assert result.status == EnvStatus.starting
    refreshed = h.store.get(env_id)
    assert refreshed.status != EnvStatus.error  # did not land back in error
    assert refreshed.issues == []
    # the Service was reconciled in place: composed app port present, identity preserved
    svc = h.core.services_named[env_id]
    assert any(p["port"] == 5000 for p in svc["spec"]["ports"])  # composed port reached the Service
    assert not any(p["name"] == "stale" for p in svc["spec"]["ports"])  # stale port replaced
    assert svc["spec"]["clusterIP"] == "10.96.0.9"  # clusterIP preserved
    assert svc["status"]["loadBalancer"]["ingress"][0]["ip"] == "10.2.1.50"  # LB IP preserved
    assert ("service", env_id) not in h.core.deleted  # no delete-and-recreate
    assert env_id in h.core.pods_named  # a pod was created


def test_retry_redrive_no_op_against_existing_pod(tmp_path: Path) -> None:
    # TS-07-02: TS-07-01 but a same-named non-terminating pod already exists → create_pod is a
    # no-op against it; bring-up completes without error.
    manifest = {"cwd": "DesignAssistant", "ports": [{"name": "web", "port": 5000, "type": "http"}]}
    git = WritingGit(manifest)
    h = _harness(tmp_path, git=git)

    env = h.service.create(REPO)
    env_id = env.env_id
    existing_pod = {"metadata": {"name": env_id}, "marker": "original"}
    h.core.pods_named[env_id] = existing_pod
    h.meta.set_op(env_id, EnvOp.stop)

    result = h.service.start(env_id)

    assert result.status == EnvStatus.starting
    refreshed = h.store.get(env_id)
    assert refreshed.status != EnvStatus.error
    assert refreshed.issues == []
    assert h.core.pods_named[env_id]["marker"] == "original"  # existing pod left in place


# --- HTTPS edge-offload front Services in bring-up + teardown (slice 026; TS-05) --------

_OFFLOAD_MANIFEST = {
    "profile": "claude-dev",
    "cwd": "DesignAssistant",
    "capabilities": {"github": "rw"},
    "ports": [{"name": "web", "port": 5000, "type": "http", "sslOffload": True}],
}


def _front_name(env_id: str, port_name: str) -> str:
    return naming.front_service_name(env_id, port_name)


def test_create_with_offloaded_port_creates_front_service(tmp_path: Path) -> None:
    # TS-05-01: create for a repo whose manifest offloads one port → the front Service is present
    # in services_named (created after the main Service in bring-up).
    git = WritingGit(_OFFLOAD_MANIFEST)
    h = _harness(tmp_path, git=git)

    env = h.service.create(REPO)
    env_id = env.env_id

    assert env_id in h.core.services_named  # the main LB Service
    front = _front_name(env_id, "web")
    assert front in h.core.services_named  # the per-port front Service
    assert h.core.services_named[front]["spec"]["type"] == "ClusterIP"
    assert (
        h.core.services_named[front]["metadata"]["annotations"]["nginx.webathome.org/server-name"]
        == f"web.{env_id}.home"
    )


def test_delete_removes_front_services(tmp_path: Path) -> None:
    # TS-05-02 (CT-06): teardown deletes the front Services alongside the main Service; no front
    # Service remains in services_named, and the deleted set includes its name.
    git = WritingGit(_OFFLOAD_MANIFEST)
    h = _harness(tmp_path, git=git)
    env = h.service.create(REPO)
    env_id = env.env_id
    front = _front_name(env_id, "web")
    assert front in h.core.services_named

    h.service.delete(env_id)

    assert front not in h.core.services_named
    assert ("service", front) in h.core.deleted
    assert ("service", env_id) in h.core.deleted  # the main Service too


def test_rebring_up_port_less_after_offload_off_deletes_straggler(tmp_path: Path) -> None:
    # TS-05-03 (A-3 / CT-04): a running env whose ONLY port was an offloaded port, then the
    # manifest is edited to drop that port so it recomposes to composed.service is None AND
    # front_services == []. A re-bring-up runs reconcile_front_services UNCONDITIONALLY (outside
    # the service-not-None block) with desired=[] and deletes the orphaned front Service — proving
    # the reconcile is de-gated from the main-Service block.
    git = WritingGit(_OFFLOAD_MANIFEST)
    h = _harness(tmp_path, git=git)
    env = h.service.create(REPO)
    env_id = env.env_id
    front = _front_name(env_id, "web")
    assert front in h.core.services_named

    # Edit the on-disk manifest to a PORT-LESS env (no ports at all): composed.service is None.
    checkout = h.meta.env_dir(env_id) / "work" / "DesignAssistant"
    _write_manifest(checkout, {"profile": "claude-dev", "cwd": "DesignAssistant"})
    # Make the pod absent so start() (not a no-op) re-drives bring-up.
    h.service.stop(env_id)
    h.service.start(env_id)

    assert front not in h.core.services_named  # straggler deleted even though env is port-less
    assert ("service", front) in h.core.deleted


# --- the env ConfigMap is the pod's compose-time snapshot (slice 218) -------------------


def _configmap_and_pod_writes(h: Harness) -> list[str]:
    """Record every env-ConfigMap write and pod create the harness's k8s client sees, in order —
    the ordering the fake's object stores cannot show."""
    log: list[str] = []
    apply_config_map, create_pod = h.k8s.apply_config_map, h.k8s.create_pod

    def logged_apply(body: dict[str, Any]) -> None:
        log.append(f"config-map {body['metadata']['name']}")
        apply_config_map(body)

    def logged_create(body: dict[str, Any]) -> None:
        log.append(f"pod {body['metadata']['name']}")
        create_pod(body)

    h.k8s.apply_config_map = logged_apply  # type: ignore[method-assign]
    h.k8s.create_pod = logged_create  # type: ignore[method-assign]
    return log


def _env_json(h: Harness, env_id: str) -> dict[str, Any]:
    return json.loads(h.core.config_maps[f"{env_id}-env"]["data"]["env.json"])


def test_env_config_map_is_written_only_immediately_before_the_pod(tmp_path: Path) -> None:
    # The invariant the mounted file's correctness rests on: every write of the env ConfigMap is
    # part of a bring-up that goes on to create the pod that mounts it, and nothing else in the
    # lifecycle writes it. A non-subPath ConfigMap volume WOULD propagate a mid-life patch into a
    # running pod, so this is what makes what a pod reads the snapshot it was composed from.
    h = _harness(tmp_path, git=WritingGit(_PORTED_MANIFEST))
    writes = _configmap_and_pod_writes(h)
    env_id = h.service.create(REPO).env_id
    assert writes == [f"config-map {env_id}-env", f"pod {env_id}"]

    _running(h, env_id)
    h.service.stop(env_id)  # touches the pod only — Secret/ConfigMap/Service untouched
    assert writes == [f"config-map {env_id}-env", f"pod {env_id}"]

    h.service.start(env_id)
    assert writes == [
        f"config-map {env_id}-env",
        f"pod {env_id}",
        f"config-map {env_id}-env",
        f"pod {env_id}",
    ]


def test_env_config_map_holds_what_the_pod_was_composed_from(tmp_path: Path) -> None:
    # An on-disk edit reaches the projection immediately (D045, read fresh every time) and the
    # mounted file only on the next bring-up — so the running pod's own file still describes the
    # pod, and the restart that applies the edit is what moves it.
    h, env_id = _running_env(tmp_path, manifest=_PORTED_MANIFEST)
    assert [p["name"] for p in _env_json(h, env_id)["ports"]] == ["web"]

    _on_disk(h, env_id, {**_PORTED_MANIFEST, "ports": [{"name": "api", "port": 8080}]})
    assert [p.name for p in h.store.get(env_id).ports] == ["api"]
    assert [p["name"] for p in _env_json(h, env_id)["ports"]] == ["web"]

    h.service.restart(env_id)
    assert [p["name"] for p in _env_json(h, env_id)["ports"]] == ["api"]


# --- the address an env without a DNS name is reached at -----------------------------------


def _give_address(h: Harness, env_id: str, address: str) -> None:
    """What a load balancer does to the env's Service, in its own time."""
    h.core.services_named[env_id]["status"] = {"load_balancer": {"ingress": [{"ip": address}]}}


def _address_arrives_at_poll(h: Harness, poll: int, address: str) -> list[float]:
    """Give the env's Service ``address`` at the ``poll``-th time the bring-up finds none. Hands
    back the clock's reading at every poll."""
    polls: list[float] = []

    def hook(safe_point: SafePoint, env_id: str) -> None:
        if safe_point is SafePoint.awaiting_address:
            polls.append(h.k8s_clock.now())
            if len(polls) == poll:
                _give_address(h, env_id, address)

    h.service.gate.on_safe_point = hook
    return polls


def test_the_first_start_waits_for_the_address_and_the_env_file_has_it(tmp_path: Path) -> None:
    # The Service comes first and the load balancer answers in its own time, so the file is composed
    # only then — and still right before its pod. The port the env asks HTTPS for is in it as well.
    manifest = {
        "cwd": "DesignAssistant",
        "ports": [
            {"name": "web", "port": 5000, "type": "http"},
            {"name": "camera", "port": 5001, "type": "http", "sslOffload": True},
        ],
    }
    h = _harness(tmp_path, git=WritingGit(manifest), overrides={"exposure": {}})
    writes = _configmap_and_pod_writes(h)
    _address_arrives_at_poll(h, 3, "192.0.2.37")

    env_id = h.service.create(REPO).env_id

    env = _env_json(h, env_id)
    assert (env["host"], env["dnsName"]) == ("192.0.2.37", None)
    assert [p["url"] for p in env["ports"]] == ["http://192.0.2.37:5000", "https://192.0.2.37:5001"]
    assert writes == [f"config-map {env_id}-env", f"pod {env_id}"]
    assert 0 < h.k8s_clock.now() < SERVICE_ADDRESS_WAIT_SECONDS


def test_an_env_the_load_balancer_gives_no_address_starts_without_one(tmp_path: Path) -> None:
    # The wait has an end, and the env comes up all the same: no host and no link in its file, and
    # nothing recorded against it. The address it has by its next start is in that start's file.
    h = _harness(tmp_path, git=WritingGit(_PORTED_MANIFEST), overrides={"exposure": {}})
    env_id = h.service.create(REPO).env_id

    assert env_id in h.core.pods_named
    assert h.meta.read(env_id).issues == []
    env = _env_json(h, env_id)
    assert env["host"] is None
    assert [p["url"] for p in env["ports"]] == [None]
    waited = h.k8s_clock.now()
    assert waited == SERVICE_ADDRESS_WAIT_SECONDS

    _give_address(h, env_id, "192.0.2.37")
    h.service.stop(env_id)
    h.service.start(env_id)
    assert _env_json(h, env_id)["host"] == "192.0.2.37"
    assert h.k8s_clock.now() == waited  # an address that is there already is waited for by nobody


@pytest.mark.parametrize(
    ("overrides", "manifest"),
    [({}, _PORTED_MANIFEST), ({"exposure": {}}, {"cwd": "DesignAssistant"})],
    ids=["a suffix", "no Service"],
)
def test_nobody_waits_for_an_address_that_would_change_nothing(
    tmp_path: Path, overrides: dict[str, Any], manifest: dict[str, Any]
) -> None:
    h = _harness(tmp_path, git=WritingGit(manifest), overrides=overrides)
    polls = _address_arrives_at_poll(h, 1, "192.0.2.37")
    env_id = h.service.create(REPO).env_id
    assert env_id in h.core.pods_named
    assert polls == []
    assert h.k8s_clock.now() == 0


def test_a_stop_during_the_wait_for_the_address_ends_it(tmp_path: Path) -> None:
    # The bring-up is overtaken while it waits: it gives up at that poll and not at the cap, and
    # writes no file for a pod it will not create. The Service stays, as on any stopped env.
    h = _harness(tmp_path, git=WritingGit(_PORTED_MANIFEST), overrides={"exposure": {}})

    def hook(safe_point: SafePoint, env_id: str) -> None:
        if safe_point is SafePoint.awaiting_address and h.k8s_clock.now() > 0:
            h.service.gate.on_safe_point = None
            h.service.stop(env_id)

    h.service.gate.on_safe_point = hook
    env_id = h.service.create(REPO).env_id

    assert h.k8s_clock.now() == SERVICE_ADDRESS_POLL_SECONDS
    assert f"{env_id}-env" not in h.core.config_maps
    assert env_id not in h.core.pods_named
    assert env_id in h.core.services_named
    assert h.store.get(env_id).status == EnvStatus.stopped
    assert h.meta.read(env_id).issues == []


def test_an_address_that_comes_with_the_stop_starts_no_pod(tmp_path: Path) -> None:
    # The wait ends with an address in hand, and the env was stopped at that same moment.
    h = _harness(tmp_path, git=WritingGit(_PORTED_MANIFEST), overrides={"exposure": {}})

    def hook(safe_point: SafePoint, env_id: str) -> None:
        if safe_point is SafePoint.awaiting_address:
            if h.core.services_named[env_id].get("status") is None:
                _give_address(h, env_id, "192.0.2.37")
            else:
                h.service.stop(env_id)

    h.service.gate.on_safe_point = hook
    env_id = h.service.create(REPO).env_id

    assert f"{env_id}-env" not in h.core.config_maps
    assert env_id not in h.core.pods_named


def test_a_delete_during_the_wait_for_the_address_leaves_nothing(tmp_path: Path) -> None:
    # The teardown waits for the bring-up's slot, which the wait gives up at its next poll; what it
    # reaps then is the Service, the one object there is.
    executor = ThreadPoolExecutor(max_workers=2)
    try:
        h = _harness(
            tmp_path,
            git=WritingGit(_PORTED_MANIFEST),
            executor=executor,
            overrides={"exposure": {}},
        )
        reached, park = threading.Event(), threading.Event()

        def hook(safe_point: SafePoint, _env_id: str) -> None:
            if safe_point is SafePoint.awaiting_address:
                reached.set()
                park.wait(timeout=5)

        h.service.gate.on_safe_point = hook
        env_id = h.service.create(REPO).env_id
        assert reached.wait(timeout=5)
        assert env_id in h.core.services_named

        h.service.delete(env_id)
        park.set()
        executor.shutdown(wait=True)

        assert env_id not in h.core.services_named
        assert env_id not in h.core.pods_named
        assert f"{env_id}-env" not in h.core.config_maps
        assert not h.meta.env_dir(env_id).exists()
    finally:
        executor.shutdown(wait=True)


# --- lifecycle gate: seam-1 safe-point interleavings (slice 062; CT-A1/A2/A6/A12) ------


def test_bringup_superseded_at_before_apply_applies_nothing(tmp_path: Path) -> None:
    # TS-02-01 (CT-A6): a competing stop fired at SafePoint.before_apply supersedes the bring-up,
    # which aborts having applied NO Kubernetes objects (op=stop).
    h = _harness(tmp_path, git=WritingGit(_PORTED_MANIFEST))

    def hook(safe_point: SafePoint, env_id: str) -> None:
        if safe_point == SafePoint.before_apply:
            h.service.gate.supersede(env_id)  # a competing stop (short-lock only, never the slot)
            h.meta.set_op(env_id, EnvOp.stop)

    h.service.gate.on_safe_point = hook
    env = h.service.create(REPO)
    env_id = env.env_id

    assert f"{env_id}-env" not in h.core.config_maps
    assert f"{env_id}-control" not in h.core.secrets
    assert env_id not in h.core.services_named
    assert env_id not in h.core.pods_named
    assert h.meta.read(env_id).op == EnvOp.stop


def test_bringup_superseded_at_before_pod_creates_no_pod(tmp_path: Path) -> None:
    # TS-02-02 (CT-A1): a competing stop fired at SafePoint.before_pod (objects already applied)
    # aborts before create_pod → no pod; op=stop derives stopped, never a live pod under op=stop.
    h = _harness(tmp_path, git=WritingGit(_PORTED_MANIFEST))

    def hook(safe_point: SafePoint, env_id: str) -> None:
        if safe_point == SafePoint.before_pod:
            h.service.gate.supersede(env_id)
            h.meta.set_op(env_id, EnvOp.stop)

    h.service.gate.on_safe_point = hook
    env = h.service.create(REPO)
    env_id = env.env_id

    assert f"{env_id}-control" in h.core.secrets  # the object block DID run before the abort
    assert env_id not in h.core.pods_named  # no pod created
    assert h.meta.read(env_id).op == EnvOp.stop
    assert h.store.get(env_id).status == EnvStatus.stopped  # not stuck stopping


def test_bringup_superseded_after_pod_issues_compensating_delete(tmp_path: Path) -> None:
    # TS-02-03 (CT-A2): a competing stop fired at SafePoint.after_pod (WITHOUT deleting the pod)
    # makes the bring-up's post-create check issue the compensating delete of the just-created pod.
    h = _harness(tmp_path, git=WritingGit(_PORTED_MANIFEST))

    def hook(safe_point: SafePoint, env_id: str) -> None:
        if safe_point == SafePoint.after_pod:
            h.service.gate.supersede(env_id)  # supersede + op only — the hook does NOT delete
            h.meta.set_op(env_id, EnvOp.stop)

    h.service.gate.on_safe_point = hook
    env = h.service.create(REPO)
    env_id = env.env_id

    assert ("pod", env_id) in h.core.deleted  # the compensating delete fired
    assert h.core.deleted.count(("pod", env_id)) == 1  # deleted ONLY by the bring-up
    assert env_id not in h.core.pods_named  # the just-created pod was removed
    assert h.meta.read(env_id).op == EnvOp.stop
    assert h.store.get(env_id).status == EnvStatus.stopped


def test_bringup_clears_a_stuck_env_error_on_success(tmp_path: Path) -> None:
    # TS-02-07 (CT-A12): a stuck-env-recorded error landing DURING an in-flight bring-up (set at
    # after_pod, still current — NO supersede) is dropped by the bring-up's clear-on-success, so
    # the env converges running, not error. This cannot arise on a plain path (start() clears the
    # error synchronously BEFORE the bring-up), so it needs the seam-1 injection.
    h = _harness(tmp_path, git=WritingGit(_PORTED_MANIFEST))

    def hook(safe_point: SafePoint, env_id: str) -> None:
        if safe_point == SafePoint.after_pod:  # still current — no supersede
            h.meta.append_issue(
                env_id,
                EnvIssue(
                    severity=IssueSeverity.error,
                    title="stuck-env boom",
                    detail="x",
                    time=datetime.now(UTC),
                ),
            )

    h.service.gate.on_safe_point = hook
    env = h.service.create(REPO)
    env_id = env.env_id

    assert h.meta.read(env_id).issues == []  # clear-on-success dropped the injected error
    _running(h, env_id)  # seed a ready pod so status derives running
    assert h.store.get(env_id).status == EnvStatus.running  # not error


# --- lifecycle gate: seam-2 genuinely-concurrent interleavings (CT-A3/A4/A5 + double-start) -


def test_delete_during_bringup_reaps_applied_objects(tmp_path: Path) -> None:
    # TS-02-04 (CT-A3): a real ThreadPoolExecutor. The bring-up parks at before_pod holding the
    # slot with the Secret/Service/ConfigMap applied (no pod). A superseding delete submits a
    # teardown that blocks on the slot; once the bring-up aborts and frees the slot, the teardown
    # reaps the applied objects and removes the folder — the real R-001 orphan-reaping under I2.
    core = FakeCoreV1()
    executor = ThreadPoolExecutor(max_workers=2)
    try:
        h = _harness(tmp_path, git=WritingGit(_PORTED_MANIFEST), core=core, executor=executor)
        park = threading.Event()
        reached = threading.Event()

        def hook(safe_point: SafePoint, _env_id: str) -> None:
            if safe_point == SafePoint.before_pod:
                reached.set()
                park.wait(timeout=5)

        h.service.gate.on_safe_point = hook

        env = h.service.create(REPO)  # bring-up runs async on the pool
        env_id = env.env_id
        assert reached.wait(timeout=5)  # parked at before_pod: objects applied, no pod
        assert f"{env_id}-control" in core.secrets
        assert env_id in core.services_named
        assert env_id not in core.pods_named

        h.service.delete(env_id)  # supersede + submit teardown (blocks on the slot)
        park.set()  # release the bring-up → it aborts, frees the slot; the teardown then reaps
        executor.shutdown(wait=True)

        assert f"{env_id}-control" not in core.secrets  # the applied objects were reaped
        assert f"{env_id}-env" not in core.config_maps
        assert env_id not in core.services_named
        assert env_id not in core.pods_named  # never a running pod
        assert not h.meta.env_dir(env_id).exists()  # the folder was removed
    finally:
        executor.shutdown(wait=True)


def test_kill_returns_without_waiting_on_parked_bringup(tmp_path: Path) -> None:
    # TS-02-05 (CT-A4): while a bring-up is parked holding the slot (in_flight=bringup), kill
    # returns promptly — it takes only the short lock and never waits on the job slot/pool (I4).
    core = FakeCoreV1()
    executor = ThreadPoolExecutor(max_workers=2)
    try:
        h = _harness(tmp_path, git=WritingGit(_PORTED_MANIFEST), core=core, executor=executor)
        park = threading.Event()
        reached = threading.Event()

        def hook(safe_point: SafePoint, _env_id: str) -> None:
            if safe_point == SafePoint.before_pod:
                reached.set()
                park.wait(timeout=5)

        h.service.gate.on_safe_point = hook

        env = h.service.create(REPO)
        env_id = env.env_id
        assert reached.wait(timeout=5)  # bring-up parked, holding the slot
        assert h.service.job_in_flight(env_id) == JobKind.bringup

        result = h.service.kill(env_id)  # must NOT block on the pool

        # kill returned WHILE the bring-up is still parked (in_flight still bringup) → never waited
        assert h.service.job_in_flight(env_id) == JobKind.bringup
        assert h.meta.read(env_id).op == EnvOp.stop  # kill recorded op=stop
        assert result.status in (EnvStatus.stopping, EnvStatus.stopped)

        park.set()  # let the (now-superseded) bring-up abort cleanly
        executor.shutdown(wait=True)
        assert env_id not in core.pods_named  # superseded → no pod left behind
    finally:
        executor.shutdown(wait=True)


def test_delete_teardown_waits_out_the_bringup_slot(tmp_path: Path) -> None:
    # TS-02-06 (CT-A5, the CT-A3 join): while the bring-up is parked at before_pod holding the
    # slot, the superseding delete's teardown is BLOCKED on the slot — it has not begun reaping
    # (at most one job at a time). Once the bring-up frees the slot, the teardown reaps.
    core = FakeCoreV1()
    executor = ThreadPoolExecutor(max_workers=2)
    try:
        h = _harness(tmp_path, git=WritingGit(_PORTED_MANIFEST), core=core, executor=executor)
        park = threading.Event()
        reached = threading.Event()
        teardown_started = threading.Event()

        def hook(safe_point: SafePoint, _env_id: str) -> None:
            if safe_point == SafePoint.before_pod:
                reached.set()
                park.wait(timeout=5)

        h.service.gate.on_safe_point = hook

        original_delete_secret = h.k8s.delete_secret

        def delete_secret_spy(name: str) -> None:  # a teardown-only op → marks reaping start
            teardown_started.set()
            original_delete_secret(name)

        h.k8s.delete_secret = delete_secret_spy  # type: ignore[method-assign]

        env = h.service.create(REPO)
        env_id = env.env_id
        assert reached.wait(timeout=5)  # bring-up parked holding the slot

        h.service.delete(env_id)  # supersede + submit teardown (must block on the slot)
        # the teardown has NOT begun reaping while the bring-up holds the slot
        assert not teardown_started.wait(timeout=0.3)
        assert f"{env_id}-control" in core.secrets  # objects still present (not yet reaped)

        park.set()  # release the bring-up → it frees the slot; the teardown then acquires + reaps
        executor.shutdown(wait=True)

        assert teardown_started.is_set()  # the teardown eventually ran
        assert f"{env_id}-control" not in core.secrets
        assert env_id not in core.services_named
        assert not h.meta.env_dir(env_id).exists()
    finally:
        executor.shutdown(wait=True)


def test_double_start_serializes_on_job_slot_with_token_reuse(tmp_path: Path) -> None:
    # TS-02-08 (design §7 / C-2): two concurrent /start bring-ups on a real pool serialize on the
    # single job slot (never overlap in the apply region), and with token reuse the control Secret
    # still holds ONE consistent controlToken; neither bring-up lands the env in error.
    core = FakeCoreV1()
    executor = ThreadPoolExecutor(max_workers=2)
    try:
        h = _harness(tmp_path, git=WritingGit(_PORTED_MANIFEST), core=core, executor=executor)
        # Establish the env + its control Secret synchronously (InlineExecutor) so the re-drive has
        # a present Secret to reuse; then switch to the real pool for the two concurrent starts.
        h.service._executor = InlineExecutor()
        env = h.service.create(REPO)
        env_id = env.env_id
        first_token = core.secrets[f"{env_id}-control"].data["controlToken"]
        h.meta.set_op(env_id, EnvOp.stop)  # so start() proceeds
        h.service._executor = executor  # real pool for the two concurrent /start bring-ups

        in_region = 0
        max_in_region = 0
        region_lock = threading.Lock()
        first_parked = threading.Event()
        release = threading.Event()

        def hook(safe_point: SafePoint, _env_id: str) -> None:
            nonlocal in_region, max_in_region
            if safe_point == SafePoint.before_apply:
                with region_lock:
                    in_region += 1
                    max_in_region = max(max_in_region, in_region)
                if not first_parked.is_set():
                    first_parked.set()
                    release.wait(timeout=5)  # park the FIRST so the second must wait on the slot
                with region_lock:
                    in_region -= 1

        h.service.gate.on_safe_point = hook

        h.service.start(env_id)  # submits bring-up #1
        h.service.start(env_id)  # submits bring-up #2
        assert first_parked.wait(timeout=5)  # #1 entered the apply region and parked
        # #2 is blocked on the slot: it cannot have entered the apply region.
        assert not release.wait(timeout=0.3)
        with region_lock:
            assert in_region == 1  # only ONE bring-up in the apply region at a time

        release.set()
        executor.shutdown(wait=True)

        assert max_in_region == 1  # the two bring-ups never overlapped (serialized on the slot)
        # token reuse kept the Secret consistent — one controlToken, unchanged from the first mint
        assert core.secrets[f"{env_id}-control"].data["controlToken"] == first_token
        refreshed = h.store.get(env_id)
        assert refreshed.status != EnvStatus.error
        assert refreshed.issues == []
    finally:
        executor.shutdown(wait=True)


# --- token-stable re-drive: the reader path (slice 062; CT-A7) --------------------------


def test_redrive_readers_return_the_pods_original_tokens(tmp_path: Path) -> None:
    # TS-03-02 (CT-A7, C-1): after a re-drive against an already-exists pod (create_pod a no-op),
    # the SHARED readers return the exact tokens the pod was started with — pinned to the read
    # path, so the consuming-service auth path stays valid (no 401 desync).
    h = _harness(tmp_path)
    env = h.service.create(REPO)
    env_id = env.env_id
    control_before = read_control_token(h.k8s, env_id)
    self_action_before = read_self_action_token(h.k8s, env_id)
    assert control_before is not None and self_action_before is not None

    # a live (already-exists) pod: create_pod is a no-op on re-drive, so the pod keeps its original
    # secretKeyRef values (they resolve once at container start).
    h.core.pods_named[env_id] = {"metadata": {"name": env_id}, "marker": "original"}
    h.meta.set_op(env_id, EnvOp.stop)

    h.service.start(env_id)  # re-drive

    assert h.core.pods_named[env_id]["marker"] == "original"  # pod kept (AlreadyExists no-op)
    assert read_control_token(h.k8s, env_id) == control_before  # reader returns the original token
    assert read_self_action_token(h.k8s, env_id) == self_action_before


def test_first_create_mints_then_redrive_reuses(tmp_path: Path) -> None:
    # TS-03-01 (CT-A8): first create mints (Secret absent), a re-drive reuses (Secret present) —
    # both tokens stable across the re-drive.
    h = _harness(tmp_path)
    env = h.service.create(REPO)
    env_id = env.env_id
    minted_control = read_control_token(h.k8s, env_id)
    minted_self_action = read_self_action_token(h.k8s, env_id)
    assert minted_control is not None and minted_self_action is not None
    h.meta.set_op(env_id, EnvOp.stop)

    h.service.start(env_id)  # re-drive

    assert read_control_token(h.k8s, env_id) == minted_control  # reused, not rotated
    assert read_self_action_token(h.k8s, env_id) == minted_self_action


class _ControlSecretReadFails(FakeCoreV1):
    """A fake whose reads of ONE named Secret fail with a NON-404 once armed (an outage, a lost
    RBAC grant, a timeout — a 404 is merely *absent*). Only that Secret: the bring-up's other reads,
    the secret catalog's above all, stay healthy so the attempt reaches the mint gate the way a real
    one does rather than diverting into recovery mode first."""

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.unreadable: str | None = None

    def read_namespaced_secret(self, name: str, _ns: str, **kwargs: Any) -> Any:
        if name == self.unreadable:
            from .conftest import _api_exception

            raise _api_exception(503, body=f'Secret "{name}" is unreadable')
        return super().read_namespaced_secret(name, _ns, **kwargs)


def test_an_unreadable_control_secret_fails_the_bring_up_instead_of_minting(
    tmp_path: Path,
) -> None:
    # R1 (#404): a re-drive that cannot READ the env's control Secret must not read that as
    # "absent" and mint over it. The pod such a pass keeps (create_pod an AlreadyExists no-op) still
    # holds the token it resolved at container start, so an overwrite 401s every later
    # controller→worker call until the pod restarts — invisibly. The attempt fails instead: the
    # stored Secret is byte-identical afterwards, the pod is untouched, and the env carries a
    # visible error.
    core = _ControlSecretReadFails()
    h = _harness(tmp_path, core=core)
    env_id = h.service.create(REPO).env_id
    stored = dict(core.secrets[f"{env_id}-control"].data)
    core.pods_named[env_id] = {"metadata": {"name": env_id}, "marker": "original"}
    core.unreadable = f"{env_id}-control"
    h.meta.set_op(env_id, EnvOp.stop)

    h.service.start(env_id)  # the re-drive whose token read fails

    assert core.secrets[f"{env_id}-control"].data == stored  # not minted over
    assert core.pods_named[env_id]["marker"] == "original"  # the pod holding it is untouched
    recorded = _recorded(h, env_id)
    assert recorded is not None
    assert recorded.title == "environment bring-up failed"
    assert recorded.detail == _BRING_UP_FAILED_DETAIL  # curated prose, never the 503 repr
    assert h.store.get(env_id).status == EnvStatus.error


# --- the checksums of the values a pod reads at its start -------------------------------

SAMBA_SECRET = SAMBA_CONFIG_BLOCK["credentialSecret"]

# The dev container's own variable, the base kubeconfig and samba's envFrom: one of each kind.
_SECRET_MANIFEST = {
    "cwd": "DesignAssistant",
    "capabilities": {"github": "none"},
    "secrets": {"OPENAI_API_KEY": "openai-api-key"},
}


def _set_secret_value(core: FakeCoreV1, secret: str, key: str, value: str) -> None:
    core.secrets.setdefault(secret, SimpleNamespace(data={})).data[key] = base64.b64encode(
        value.encode()
    ).decode()


def _secret_harness(tmp_path: Path, core: FakeCoreV1, manifest: Any = _SECRET_MANIFEST) -> Harness:
    _set_secret_value(core, SAMBA_SECRET, "PASSWORD_pvginkel", "samba-value")
    h = _harness(
        tmp_path, git=WritingGit(manifest), core=core, overrides={"samba": SAMBA_CONFIG_BLOCK}
    )
    _set_secret_value(core, CATALOG_SECRET_NAME, "openai-api-key", "openai-value")
    _set_secret_value(core, CATALOG_SECRET_NAME, "kubeconfig", "kubeconfig-value")
    return h


def _pod_checksums(core: FakeCoreV1, env_id: str) -> dict[str, dict[str, str]]:
    pod = core.pods_named[env_id]
    return json.loads(pod["metadata"]["annotations"][SECRET_CHECKSUMS_ANNOTATION])


def _replace_pod(h: Harness, env_id: str) -> None:
    """The env's pod goes and the next bring-up composes another one."""
    h.core.pods_named.pop(env_id)
    h.meta.set_op(env_id, EnvOp.stop)
    h.service.start(env_id)


def test_a_bring_up_stamps_the_pod_with_a_checksum_per_value(tmp_path: Path) -> None:
    core = FakeCoreV1()
    h = _secret_harness(tmp_path, core)
    env_id = h.service.create(REPO).env_id

    first = _pod_checksums(core, env_id)
    assert {name: set(keys) for name, keys in first.items()} == {
        CATALOG_SECRET_NAME: {"openai-api-key", "kubeconfig"},
        SAMBA_SECRET: {"PASSWORD_pvginkel"},
    }

    # A later pod of the env, over the same values, says the same: the key was not minted again.
    key = core.secrets[f"{env_id}-control"].data["checksumKey"]
    _replace_pod(h, env_id)
    assert core.secrets[f"{env_id}-control"].data["checksumKey"] == key
    assert _pod_checksums(core, env_id) == first

    # …and over one changed value, that one alone differs.
    _set_secret_value(core, SAMBA_SECRET, "PASSWORD_pvginkel", "samba-value-2")
    _replace_pod(h, env_id)
    changed = _pod_checksums(core, env_id)
    assert changed[SAMBA_SECRET] != first[SAMBA_SECRET]
    assert changed[CATALOG_SECRET_NAME] == first[CATALOG_SECRET_NAME]


def test_a_checksum_key_is_each_environments_own(tmp_path: Path) -> None:
    core = FakeCoreV1()
    h = _secret_harness(tmp_path, core)
    one = h.service.create(REPO).env_id
    other = h.service.create(REPO).env_id
    keys = {core.secrets[f"{env_id}-control"].data["checksumKey"] for env_id in (one, other)}
    assert len(keys) == 2
    assert _pod_checksums(core, one)[SAMBA_SECRET] != _pod_checksums(core, other)[SAMBA_SECRET]


def test_a_bring_up_that_keeps_a_live_pod_leaves_its_checksums(tmp_path: Path) -> None:
    # The checksums say what THAT pod started with. A re-drive over a changed value must not make
    # the kept pod look current, and must not re-key the env under it.
    core = FakeCoreV1()
    h = _secret_harness(tmp_path, core)
    env_id = h.service.create(REPO).env_id
    first = _pod_checksums(core, env_id)
    key = core.secrets[f"{env_id}-control"].data["checksumKey"]

    _set_secret_value(core, CATALOG_SECRET_NAME, "openai-api-key", "openai-value-2")
    h.meta.set_op(env_id, EnvOp.stop)
    h.service.start(env_id)  # create_pod an AlreadyExists no-op

    assert _pod_checksums(core, env_id) == first
    assert core.secrets[f"{env_id}-control"].data["checksumKey"] == key


def test_a_control_secret_without_a_checksum_key_gets_one_beside_its_tokens(
    tmp_path: Path,
) -> None:
    # An env brought up before there were checksums: its Secret holds the two tokens alone, and a
    # kept pod still holds both, so the bring-up mints the key and nothing else.
    core = FakeCoreV1()
    h = _secret_harness(tmp_path, core)
    env_id = h.service.create(REPO).env_id
    stored = core.secrets[f"{env_id}-control"].data
    stored.pop("checksumKey")
    tokens = dict(stored)

    _replace_pod(h, env_id)

    after = dict(core.secrets[f"{env_id}-control"].data)
    assert after.pop("checksumKey")
    assert after == tokens
    assert _pod_checksums(core, env_id)[SAMBA_SECRET]


@pytest.mark.parametrize("refused_by", ["manifest", "catalog"])
def test_the_recovery_floor_is_stamped_with_what_it_reads(tmp_path: Path, refused_by: str) -> None:
    # The floor references no catalog key and carries samba like every pod, so samba's password is
    # what it can fall behind on.
    core = FakeCoreV1()
    manifest = {"cwd": "DA", "services": ["ghost"]} if refused_by == "manifest" else None
    h = _secret_harness(tmp_path, core, manifest or _SECRET_MANIFEST)
    if refused_by == "catalog":
        core.secrets.pop(CATALOG_SECRET_NAME)

    env_id = h.service.create(REPO).env_id

    assert h.meta.read(env_id).mode is EnvMode.recovery
    checksums = _pod_checksums(core, env_id)
    assert {name: set(keys) for name, keys in checksums.items()} == {
        SAMBA_SECRET: {"PASSWORD_pvginkel"}
    }


def test_a_secret_unreadable_for_its_checksum_fails_no_bring_up(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    # Before the checksums, a bring-up never read samba's Secret: the kubelet does. A read of it
    # that fails now costs the pod that one checksum and a warning, and nothing else about the pod.
    core = _ControlSecretReadFails()
    h = _secret_harness(tmp_path, core)
    env_id = h.service.create(REPO).env_id
    healthy = copy.deepcopy(core.pods_named[env_id])
    core.unreadable = SAMBA_SECRET

    with caplog.at_level(logging.WARNING, logger="kubecoder_controller.secret_checksums"):
        _replace_pod(h, env_id)

    assert _recorded(h, env_id) is None
    assert h.meta.read(env_id).mode is EnvMode.normal
    checksums = _pod_checksums(core, env_id)
    assert SAMBA_SECRET not in checksums
    assert set(checksums[CATALOG_SECRET_NAME]) == {"openai-api-key", "kubeconfig"}
    assert core.pods_named[env_id]["spec"] == healthy["spec"]
    assert [r.getMessage() for r in caplog.records] == [
        f"env {env_id}: Secret {SAMBA_SECRET} could not be read (503); it goes without a checksum"
    ]


def test_the_values_are_read_before_the_pod_is_created(tmp_path: Path) -> None:
    # A value that changes in between must leave the pod with the older checksum. Read after the
    # create, it would stamp a pod that holds the old value as current.
    class _ChangesAtTheCreate(FakeCoreV1):
        def create_namespaced_pod(self, _ns: str, body: Any, **kw: Any) -> Any:
            _set_secret_value(self, SAMBA_SECRET, "PASSWORD_pvginkel", "renewed")
            return super().create_namespaced_pod(_ns, body, **kw)

    core = _ChangesAtTheCreate()
    h = _secret_harness(tmp_path, core)
    env_id = h.service.create(REPO).env_id
    at_create = _pod_checksums(core, env_id)[SAMBA_SECRET]
    _replace_pod(h, env_id)  # now over the renewed value throughout
    assert _pod_checksums(core, env_id)[SAMBA_SECRET] != at_create


def test_no_value_and_no_checksum_key_leaves_the_composition(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    # The value is read to make the checksum and is then gone: no object the bring-up applied, no
    # file on the share and no log line holds one. The key stands in the control Secret alone.
    core = FakeCoreV1()
    h = _secret_harness(tmp_path, core)
    with caplog.at_level(logging.DEBUG):
        env_id = h.service.create(REPO).env_id

    key = core.secrets[f"{env_id}-control"].data["checksumKey"]
    files = "".join(
        path.read_text(encoding="utf-8", errors="replace")
        for path in tmp_path.rglob("*")
        if path.is_file()
    )
    applied = json.dumps([core.pods_named[env_id], core.config_maps, core.services_named])
    control = json.dumps(core.secrets[f"{env_id}-control"].data)
    for value in ("samba-value", "openai-value", "kubeconfig-value"):
        for form in (value, base64.b64encode(value.encode()).decode()):
            for place in (files, applied, control, caplog.text):
                assert form not in place
    for place in (files, applied, caplog.text):
        assert key not in place
    for checksums in _pod_checksums(core, env_id).values():
        for checksum in checksums.values():
            assert checksum not in caplog.text
            assert checksum not in files


# --- teardown durability: pod-gone wait + metadata-last (slice 062; CT-A9) --------------


def test_teardown_waits_for_pod_gone_before_removing_folder(tmp_path: Path) -> None:
    # TS-05-01 (CT-A9): with a pod that lingers Terminating (linger_delete_polls>0), the teardown
    # does NOT remove the env folder until wait_for_pod_gone confirms the pod is gone — asserted
    # layout-agnostically via meta.env_dir + a timeline of the two operations.
    core = FakeCoreV1(linger_delete_polls=2)
    h = _harness(tmp_path, core=core)
    env = h.service.create(REPO)
    env_id = env.env_id
    env_dir = h.meta.env_dir(env_id)
    assert env_dir.is_dir()

    timeline: list[str] = []
    original_wait = h.k8s.wait_for_pod_gone

    def wait_spy(name: str) -> bool:
        result = original_wait(name)
        timeline.append(f"pod-gone={result}")
        return result

    h.k8s.wait_for_pod_gone = wait_spy  # type: ignore[method-assign]

    original_remove = h.service._storage.remove_env

    def remove_spy(eid: str) -> None:
        # at removal time the pod must already be gone AND the folder must still exist
        exists = h.meta.env_dir(eid).exists()
        timeline.append(f"remove(exists={exists},pod={eid in core.pods_named})")
        original_remove(eid)

    h.service._storage.remove_env = remove_spy  # type: ignore[method-assign]

    h.service.delete(env_id)

    assert timeline == ["pod-gone=True", "remove(exists=True,pod=False)"]
    assert not env_dir.exists()  # removed only after the pod cleared


def test_teardown_pod_wont_terminate_records_error_keeps_folder(tmp_path: Path) -> None:
    # TS-05-01 sibling: a pod that never terminates makes wait_for_pod_gone return False → teardown
    # records an error and keeps the folder (metadata.json present → resumable next pass).
    h = _harness(tmp_path)
    env = h.service.create(REPO)
    env_id = env.env_id
    env_dir = h.meta.env_dir(env_id)

    h.k8s.wait_for_pod_gone = lambda _name: False  # type: ignore[method-assign]

    h.service.delete(env_id)

    refreshed = h.store.get(env_id)
    recorded = _recorded(h, env_id)
    assert refreshed is not None
    assert recorded is not None  # recorded, not swallowed
    assert recorded.title == "environment teardown failed"
    assert env_dir.exists()  # folder kept → resumable
    assert h.meta.read(env_id) is not None


# --- slice 058: shared-repo clone routing (TS-07, CT-01/CT-02/CT-04/CT-06, D122) --------

_SHARED_EXTRA = {"url": "https://github.com/netide/Thing.git", "path": "libs/thing", "shared": True}
_ORDINARY_EXTRA = {"url": "https://github.com/pvginkel/Lib.git", "path": "Lib"}


def test_bring_up_routes_shared_to_repos_and_ordinary_to_work(tmp_path: Path) -> None:
    # TS-07-01 (CT-01/CT-06/RE-01): a shared extra clones into <slug>/repos/<repo-slug> (NOT work/)
    # and is chowned to the env uid; an ordinary extra still clones into work/<path>.
    manifest = {"cwd": "DesignAssistant", "repos": [_SHARED_EXTRA, _ORDINARY_EXTRA]}
    git = WritingGit(manifest)
    h = _harness(tmp_path, git=git)
    chowned: list[str] = []
    h.storage.chown_shared_repo = lambda _env_id, slug: chowned.append(slug)  # type: ignore[method-assign]

    env = h.service.create(REPO)
    env_id = env.env_id
    storage = StorageManager(h.config)
    shared_dest = str(storage.shared_repo_dir(env_id, "netide-thing"))
    ordinary_dest = str(storage.work_dir(env_id) / "Lib")

    cloned_dests = [dest for _url, dest, _ref in git.clones]
    assert shared_dest in cloned_dests  # shared → repos/
    assert ordinary_dest in cloned_dests  # ordinary → work/
    # the shared clone is NOT under this env's work/
    assert str(storage.work_dir(env_id)) not in shared_dest
    # the fresh shared clone was handed to the env uid (chown_env_work never reaches repos/)
    assert chowned == ["netide-thing"]
    # no error recorded
    assert h.store.get(env_id).status != EnvStatus.error


def test_retargeted_clone_host_governs_primary_and_shared_clones(tmp_path: Path) -> None:
    # slice 202: a deployment that sets github.cloneHost clones the primary repo on that host, and
    # a shared extra served from it is accepted and routed to the project pool — the GitHub
    # Enterprise bring-up the fixed github.com literal refused at the clone.
    shared = {"url": "https://ghe.example/netide/Thing.git", "path": "libs/thing", "shared": True}
    git = WritingGit({"cwd": "DesignAssistant", "repos": [shared]})
    h = _harness(tmp_path, git=git, overrides={"github": {"cloneHost": "ghe.example"}})

    env = h.service.create(REPO)

    assert h.meta.read(env.env_id).mode is EnvMode.normal  # nothing refused at the clone
    assert h.store.get(env.env_id).status != EnvStatus.error  # nor at the compose that follows
    assert git.clones[0][0] == "https://ghe.example/pvginkel/DesignAssistant.git"
    shared_dest = str(StorageManager(h.config).shared_repo_dir(env.env_id, "netide-thing"))
    assert shared_dest in [dest for _url, dest, _ref in git.clones]
    # the pod overmounts that same clone: the composer derives the slug off the configured host too
    dev = h.core.pods_named[env.env_id]["spec"]["containers"][0]
    assert {"name": "sharedrepo-netide-thing", "mountPath": "/work/libs/thing"} in dev[
        "volumeMounts"
    ]


def test_shared_repo_deduped_per_project_second_clone_is_noop(tmp_path: Path) -> None:
    # TS-07-02 (CT-02/CT-04): two envs of ONE project both marking one URL shared resolve to ONE
    # shared folder; the second bring-up's clone-if-absent is a no-op.
    manifest = {"cwd": "DesignAssistant", "repos": [_SHARED_EXTRA]}
    git = WritingGit(manifest, materialize=True)
    h = _harness(tmp_path, git=git)

    env_a = h.service.create(REPO)
    env_b = h.service.create(REPO)  # same repo → same slug, different hash
    storage = StorageManager(h.config)
    shared_a = storage.shared_repo_dir(env_a.env_id, "netide-thing")
    shared_b = storage.shared_repo_dir(env_b.env_id, "netide-thing")

    assert shared_a == shared_b  # one folder for the whole project
    # exactly ONE clone recorded to that shared folder (the second was a clone-if-absent no-op)
    shared_clones = [d for _u, d, _r in git.clones if d == str(shared_a)]
    assert shared_clones == [str(shared_a)]


def test_unsafe_shared_url_enters_recovery_before_provision(tmp_path: Path) -> None:
    # TS-07-04 (CT-03) under slice 151: an unparseable shared url still fails validate_shared_repos
    # BEFORE any clone — and now enters recovery instead of failing the attempt. The guard's hazard
    # is what must not regress: the floor declares no shared repos, so the refused url is never
    # cloned.
    manifest = {
        "cwd": "DesignAssistant",
        "repos": [{"url": "git@github.com:o/r.git", "path": "x", "shared": True}],
    }
    git = WritingGit(manifest)
    h = _harness(tmp_path, git=git)

    env = h.service.create(REPO)
    refreshed = h.store.get(env.env_id)
    assert refreshed.status != EnvStatus.error
    assert _recorded(h, env.env_id) is None
    assert h.meta.read(env.env_id).mode is EnvMode.recovery
    assert env.env_id in h.core.pods_named  # the environment runs
    assert len(git.clones) == 1  # the primary only — the refused url never reached a clone


@pytest.mark.parametrize("shared", [True, False])
def test_extra_on_primary_repo_path_enters_recovery_before_provision(
    tmp_path: Path, shared: bool
) -> None:
    # slice 130's guard under slice 151: an extra whose path IS the primary repo's checkout dir
    # ('DesignAssistant', from REPO) is still refused at the create seam BEFORE any clone — the
    # shared clone never overmounts the primary checkout and the ordinary one never silently skips
    # its own clone. The env now enters recovery rather than dying, and the floor declares no
    # extras, so the refusal is ignored rather than admitted.
    extra = {
        "url": "https://github.com/netide/Thing.git",
        "path": "DesignAssistant",
        "shared": shared,
    }
    git = WritingGit({"cwd": "DesignAssistant", "repos": [extra]})
    h = _harness(tmp_path, git=git)

    env = h.service.create(REPO)
    refusal = h.meta.read(env.env_id).recovery_refusal
    assert h.store.get(env.env_id).status != EnvStatus.error
    assert _recorded(h, env.env_id) is None
    assert refusal is not None and "primary repo's checkout directory" in refusal
    assert env.env_id in h.core.pods_named  # the environment runs
    assert len(git.clones) == 1  # the primary only — the extra never reached the clone loop


# --- slice 103: the stored issue list's three clear rules (CT-29/CT-30) ------------------
#
# The list describes THE LAST BRING-UP ATTEMPT: cleared synchronously at the entry point (rule 1),
# cleared again at the top of the attempt's own execution (rule 2 — the entry-point clear fires
# before the attempt is even queued, and the job slot is taken on the worker thread, so an
# out-of-band recorder can append across an unbounded queued window), and on success scoped to
# `error` entries only (rule 3 — a warning the attempt itself recorded is exactly what the operator
# must still be told about a green env; the chown warnings and the tunnel-slot degrade land there).

ERR = EnvIssue(severity=IssueSeverity.error, title="an out-of-band verdict", detail="stale")
WARN = EnvIssue(severity=IssueSeverity.warning, title="degraded", detail="a service was dropped")


class AppendingGit(WritingGit):
    """A git client that appends an issue from **inside** the bring-up's execution.

    The clone runs after rule 2's clear and before the success tail, which is precisely the window a
    warning the attempt records about itself lands in — so this exercises rule 3 without depending
    on which producer filed the warning."""

    def __init__(self, manifest: Any, store: MetadataStore, env_id: str, *issues: EnvIssue) -> None:
        super().__init__(manifest)
        self._store = store
        self._env_id = env_id
        self._issues = issues
        self.appended = False

    def clone_if_absent(self, url: str, dest: Any, ref: str | None = None) -> bool:
        result = super().clone_if_absent(url, dest, ref)
        if not self.appended:
            for issue in self._issues:
                self._store.append_issue(self._env_id, issue)
            self.appended = True
        return result


def test_start_clears_the_list_the_moment_the_request_is_accepted(tmp_path: Path) -> None:
    # CT-30 rule 1, and the observable timing the manual promises: the previous attempt's entries
    # are dropped when the operator Starts the env — up front, not held back until the build works.
    h, env_id = _stopped_env(tmp_path)
    h.meta.append_issue(env_id, ERR)
    h.meta.append_issue(env_id, WARN)
    h.service._executor = DeferredExecutor()  # the bring-up must NOT run: rule 1 alone is on trial

    h.service.start(env_id)

    assert h.meta.read(env_id).issues == []  # both severities, gone at the entry point


def test_reset_clears_the_list_the_moment_the_request_is_accepted(tmp_path: Path) -> None:
    # CT-30 rule 1: /reset is an explicit, independent clear — the same synchronous drop as /start.
    h, env_id = _stopped_env(tmp_path)
    h.meta.append_issue(env_id, ERR)
    h.service._executor = DeferredExecutor()

    h.service.reset(env_id)

    assert h.meta.read(env_id).issues == []


def test_a_refused_admission_leaves_the_recorded_failure_intact(tmp_path: Path) -> None:
    # The ordering rule 1 must preserve: `check_admission` runs BEFORE the clear, so a /start that
    # is refused leaves the env's recorded failure standing. `upgrade_roll` relies on exactly this
    # (its `_unrecorded_state` reasons about an env that "arrived already carrying an error", and
    # names `start` raising admission before the clear as the reason nothing drops it).
    h, env_id = _stopped_env(tmp_path)
    h.meta.append_issue(env_id, ERR)

    def refuse(**_kwargs: Any) -> None:
        raise ProblemException(409, ProblemType.conflict, "at the environment cap")

    h.service._capacity.check_admission = refuse  # type: ignore[method-assign]

    with pytest.raises(ProblemException):
        h.service.start(env_id)

    assert h.meta.read(env_id).issues == [ERR]  # untouched — the clear never ran


def test_an_entry_appended_while_the_bringup_is_queued_does_not_survive_it(
    tmp_path: Path,
) -> None:
    # CT-30 RULE 2, in isolation. The entry-point clear fires before the attempt is queued, and the
    # job slot is acquired on the worker thread — so `job_in_flight` reports nothing for an
    # unbounded window in which the stuck-env detector (or departure) can append. Without the
    # clear at the top of the attempt's own execution, that entry outlives the attempt that
    # disproved it and latches a permanent `error` on an env that came up healthy.
    executor = DeferredExecutor()
    h, env_id = _stopped_env(tmp_path)
    h.service._executor = executor

    h.service.start(env_id)  # accepted; rule 1 clears; the bring-up is QUEUED
    assert h.service.job_in_flight(env_id) is None  # …holding no slot, for an unbounded time
    h.meta.append_issue(env_id, ERR)  # an out-of-band recorder gets in
    assert h.store.get(env_id).status == EnvStatus.error

    executor.run_pending()  # …and now the attempt actually runs

    assert h.meta.read(env_id).issues == []
    _running(h, env_id)
    assert h.store.get(env_id).status == EnvStatus.running  # it converges, it does not stick


def test_job_pending_reports_the_queued_bringup_a_wait_anchors_on(tmp_path: Path) -> None:
    # Slice 216: an ① `wait=ready|settled` on an op route may be satisfied only by state from the
    # bring-up that call scheduled, so it needs the queued window `job_in_flight` reports nothing
    # for. The count is bumped by the submitting op itself and dropped when the job ends.
    executor = DeferredExecutor()
    h, env_id = _stopped_env(tmp_path)
    h.service._executor = executor
    assert h.service.job_pending(env_id) is False

    h.service.start(env_id)  # accepted; the bring-up is QUEUED

    assert h.service.job_in_flight(env_id) is None  # …holding no slot
    assert h.service.job_pending(env_id) is True  # …but outstanding, which is the anchor
    executor.run_pending()
    assert h.service.job_pending(env_id) is False


def test_a_submit_the_pool_refuses_leaves_no_job_pending(tmp_path: Path) -> None:
    # The submit/job pair is what the anchor rests on. A pool that refuses the handoff (the
    # shutdown race) must not leave a job outstanding for a run that will never happen — every
    # later wait on that env would then be answered by nothing but its own expiry.
    h, env_id = _stopped_env(tmp_path)

    class _ShutdownPool:
        def submit(self, *_args: Any, **_kwargs: Any) -> None:
            raise RuntimeError("cannot schedule new futures after shutdown")

    h.service._executor = _ShutdownPool()  # type: ignore[assignment]

    with pytest.raises(RuntimeError):
        h.service.start(env_id)

    assert h.service.job_pending(env_id) is False


def test_a_warning_appended_while_the_bringup_is_queued_does_not_survive_it(
    tmp_path: Path,
) -> None:
    # RULE 2 ISOLATED. For an ERROR, the queued-window entry is covered twice over — rule 2 erases
    # it, and rule 3 would drop it on success anyway — so an error-only test cannot tell the two
    # apart. A WARNING can: rule 3 deliberately KEEPS warnings, so if this entry is gone after the
    # attempt, it is rule 2 that took it. That is the stated boundary of rule 3's guarantee — a
    # warning survives an attempt only if the attempt's own EXECUTION recorded it; one that landed
    # in the queued window belongs to no attempt and is erased.
    executor = DeferredExecutor()
    h, env_id = _stopped_env(tmp_path)
    h.service._executor = executor

    h.service.start(env_id)  # accepted; rule 1 clears; the bring-up is QUEUED
    h.meta.append_issue(env_id, WARN)  # …and something appends across the queued window

    executor.run_pending()  # the attempt runs and succeeds

    assert h.meta.read(env_id).issues == []  # rule 3 would have kept it; rule 2 did not


def test_a_stale_queued_entry_is_gone_even_when_the_attempt_fails(tmp_path: Path) -> None:
    # RULE 2's other half: the list describes THE LAST ATTEMPT, including a failed one. Rule 3 only
    # runs on the success tail, so a failing attempt has nothing but rule 2 to erase what was
    # recorded before it started — and without that, the operator's error card would mix a stale
    # out-of-band verdict in with the failure that actually just happened.
    executor = DeferredExecutor()
    h, env_id = _stopped_env(tmp_path)
    h.service._executor = executor
    h.service._git = WritingGit(fail=True)  # this attempt will fail in the clone

    h.service.start(env_id)
    h.meta.append_issue(env_id, ERR)  # a stale verdict, appended while queued

    executor.run_pending()

    recorded = h.meta.read(env_id).issues
    assert [issue.title for issue in recorded] == ["environment bring-up failed"]
    assert ERR not in recorded  # the previous attempt's verdict is not mixed into this one


def test_a_warning_appended_during_the_attempt_survives_a_successful_bringup(
    tmp_path: Path,
) -> None:
    # CT-30 RULE 3, and THE guarantee the warning families file against: a warning recorded by an
    # attempt that then SUCCEEDS is still there afterwards. This is the test a later "tidy the
    # on-success clear back to unconditional" change must break — without it, an env comes up green
    # with no record of the warning its own attempt filed.
    h = _harness(tmp_path)
    env = h.service.create(REPO)  # the create's bring-up ran inline and succeeded
    env_id = env.env_id
    h.service._git = AppendingGit({"cwd": "DesignAssistant"}, h.meta, env_id, WARN)

    h.service.start(env_id)  # a second, successful attempt — the warning lands mid-execution

    assert h.meta.read(env_id).issues == [WARN]  # survived its own attempt's success
    _running(h, env_id)
    assert h.store.get(env_id).status == EnvStatus.running  # …without making the env `error`


def test_the_on_success_clear_takes_the_errors_and_leaves_the_warnings(
    tmp_path: Path,
) -> None:
    # RULE 3's SCOPING, on trial by itself. The warning-only test above passes even against an
    # unconditional clear-on-success, because the read gate (`has_error`) short-circuits before the
    # clear runs at all. Only a MIXED attempt — one that records both, so the gate opens — puts the
    # severity scoping itself under test. This is the test that fails when someone "tidies"
    # `clear_error_issues` back into `clear_issues`.
    h = _harness(tmp_path)
    env = h.service.create(REPO)
    env_id = env.env_id
    h.service._git = AppendingGit({"cwd": "DesignAssistant"}, h.meta, env_id, WARN, ERR)

    h.service.start(env_id)

    assert h.meta.read(env_id).issues == [WARN]  # the error dropped, the warning kept


def test_an_error_appended_during_the_attempt_is_gone_after_a_successful_bringup(
    tmp_path: Path,
) -> None:
    # The OTHER half of rule 3, and the parity-with-today property: a successful attempt PROVES no
    # error is current, so an error still standing at success is a stale out-of-band one and is
    # dropped — exactly what the on-success clear has always done. Without this test an
    # unconditional-KEEP implementation would pass the warning test above.
    h = _harness(tmp_path)
    env = h.service.create(REPO)
    env_id = env.env_id
    h.service._git = AppendingGit({"cwd": "DesignAssistant"}, h.meta, env_id, ERR)

    h.service.start(env_id)

    assert h.meta.read(env_id).issues == []
    _running(h, env_id)
    assert h.store.get(env_id).status == EnvStatus.running


def test_a_superseded_bringup_leaves_what_it_appended_standing(tmp_path: Path) -> None:
    # The safe-point edge, decided rather than incidental: an abort at a safe point clears NOTHING.
    # A supersede says the operator changed their mind, not that the entry was wrong — and the env
    # is heading for stopped/deleting, where `derive_status` never reads the list anyway. The next
    # attempt begins by clearing, so nothing accumulates.
    executor = DeferredExecutor()
    h = _harness(tmp_path, executor=executor)
    env = h.service.create(REPO)
    env_id = env.env_id
    executor.pending.clear()  # drop the create's own queued bring-up
    h.service._git = AppendingGit({"cwd": "DesignAssistant"}, h.meta, env_id, WARN)

    h.service.start(env_id)  # queued
    h.service.stop(env_id)  # …and superseded before it runs (gate generation moves)
    executor.run_pending()  # the attempt runs, appends, and aborts at safe point 1

    assert h.meta.read(env_id).issues == [WARN]  # left standing, deliberately
    assert env_id not in h.core.pods_named  # …and it really did abort: no pod was created


def test_a_recorded_error_reaches_the_wire_through_the_channel_and_the_rider(
    tmp_path: Path,
) -> None:
    # What used to be the guard against a `last_error` shim. That field is now DELETED outright, so
    # "nothing reconstructs it" is enforced by the schema itself (`Environment` is extra="forbid"
    # and has no such field) rather than by an assertion here. What still needs pinning is where a
    # recorded error actually surfaces: the channel, and the curated `status_reason` rider that was
    # re-sourced onto the stored list rather than removed with the field (CT-33).
    #
    # Driven through an OUT-OF-BAND recorder (the shape stuck_env.py, departure.py and the upgrade
    # roll file), because the bring-up's own catch-all records no detail at all — against it the
    # rider assertion below would hold vacuously, None == None. That withholding is per exception
    # class: a curated detail is exactly the kind that stays on both surfaces. (The two arms this
    # used to drive are both gone — an invalid manifest and an unusable catalog now enter recovery
    # instead of recording an error.)
    h = _harness(tmp_path, git=WritingGit({"cwd": "DesignAssistant"}))
    env = h.service.create(REPO)
    h.meta.append_issue(
        env.env_id,
        EnvIssue(
            severity=IssueSeverity.error,
            title="the environment's pod went away",
            detail="Kubernetes removed the pod out of band. Start the environment again.",
        ),
    )

    projected = h.store.get(env.env_id)
    assert projected.status == EnvStatus.error  # the failure IS recorded…
    assert h.meta.read(env.env_id).has_error
    # …and it reaches a consumer on the channel, at error severity to match the status
    assert [i.severity for i in projected.issues] == [IssueSeverity.error]
    detail = h.meta.read(env.env_id).latest_error.detail
    assert detail is not None
    assert projected.status_reason == detail


def test_a_teardown_that_keeps_failing_records_one_entry_not_one_per_retry(
    tmp_path: Path,
) -> None:
    # RULE 2's TEARDOWN HALF. A teardown that cannot finish (a pod wedged Terminating — the R-003
    # case the system is designed to survive) is re-submitted by the stuck-env pass's delete-resume
    # on EVERY tick, indefinitely. An `op=delete` env reaches no other clear: /start refuses it 409
    # before its clear, /reset refuses anything not `stopped`, and stop/kill refuse it 409 too. So
    # without the teardown's own clear each retry appended another identical entry to a durable
    # record no operator action can prune — ~60/hour, forever. The overwrite this task replaced held
    # exactly one; the attempt-owns-the-list rule is what keeps that true.
    h = _harness(tmp_path)
    env_id = h.service.create(REPO).env_id
    h.k8s.wait_for_pod_gone = lambda _name: False  # type: ignore[method-assign]

    h.service.delete(env_id)
    for _ in range(4):
        h.service.resume_delete(env_id)  # four stuck-env ticks

    issues = h.meta.read(env_id).issues
    assert [issue.title for issue in issues] == ["environment teardown failed"]
    assert h.store.get(env_id).status == EnvStatus.deleting  # …and it is still resumable


def test_the_bring_up_catch_all_records_a_curated_detail_and_no_exception_text(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    # #268. What the catch-all arm catches is an httpx/k8s/git exception, and its repr names
    # nothing the operator can act on — so it reaches neither wire surface: not the entry's
    # `detail`, not the `status_reason` rider the store derives from that detail. What does reach
    # them is prose written for this failure — the state the env is left in and the control that
    # retries it — while the raw text stays in the log, where the diagnosis belongs.
    h = _harness(tmp_path, git=WritingGit(fail=True))  # the clone raises GitError("clone exploded")

    with caplog.at_level(logging.ERROR, logger="kubecoder_controller.environment_service"):
        env = h.service.create(REPO)

    recorded = _recorded(h, env.env_id)
    assert recorded.title == "environment bring-up failed"
    assert recorded.detail == _BRING_UP_FAILED_DETAIL
    assert "Start it again" in recorded.detail  # the next step, not just the symptom
    projected = h.store.get(env.env_id)
    assert projected.status == EnvStatus.error  # the env is still held for inspection…
    assert projected.status_reason == _BRING_UP_FAILED_DETAIL  # …and the rider says the same
    assert "clone exploded" not in json.dumps(projected.model_dump(mode="json"))
    assert "clone exploded" in caplog.text  # the diagnosis is kept, off the wire


def test_the_teardown_catch_all_records_a_curated_detail_and_no_exception_text(
    tmp_path: Path,
) -> None:
    # The same arm's teardown half (#268): a pod that will not go raises out of _teardown_locked,
    # and that sentence is controller-internal too — but the env is left half-deleted, which the
    # operator IS owed, along with the verb that re-triggers the teardown.
    h = _harness(tmp_path)
    env_id = h.service.create(REPO).env_id
    h.k8s.wait_for_pod_gone = lambda _name: False  # type: ignore[method-assign]

    h.service.delete(env_id)

    recorded = _recorded(h, env_id)
    assert recorded.title == "environment teardown failed"
    assert recorded.detail == _TEARDOWN_FAILED_DETAIL
    assert "Delete it again" in recorded.detail
    assert "still terminating" not in recorded.detail  # not _teardown_locked's own RuntimeError
    assert h.store.get(env_id).status_reason == _TEARDOWN_FAILED_DETAIL


def test_an_unreadable_readback_refuses_without_stating_an_invariant(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    # The guard every verb runs its snapshot through. Its premise — the record was just written, so
    # it must be readable — is the controller's own invariant and said nothing to the operator; what
    # they get instead names what happened to their environment and what to do about it. The env id
    # goes to the log, which a rendered ProblemException does not write: on `create` the request
    # carries no id, so this line is the only place the raced-away env is named.
    h = _harness(tmp_path)

    with caplog.at_level(logging.ERROR, logger="kubecoder_controller.environment_service"):
        with pytest.raises(ProblemException) as exc:
            h.service._require_env("env-raced-away")

    problem = exc.value.problem
    assert problem.status == 500 and problem.type == ProblemType.internal  # unmoved
    assert "vanished" not in problem.title  # the invariant it used to state
    assert "run it again if it did not" in problem.detail  # what the operator does about it
    assert "env-raced-away" not in json.dumps(problem.model_dump(mode="json"))
    assert "env-raced-away" in caplog.text


def test_stop_clears_the_recorded_error_and_keeps_the_warnings(tmp_path: Path) -> None:
    # CLEAR RULE 4 (#210). An out-of-band verdict — an eviction, say — used to ride an env the
    # operator DELIBERATELY stopped, as a live `error` entry and as the header's `status_reason`
    # rider, until the next Start. A commanded Stop drops it; a warning is not a failure and
    # survives, exactly as it does under the on-success clear.
    h = _harness(tmp_path)
    env_id = h.service.create(REPO).env_id
    _running(h, env_id)
    h.meta.append_issue(env_id, WARN)
    h.meta.append_issue(env_id, ERR)

    result = h.service.stop(env_id)

    assert h.meta.read(env_id).issues == [WARN]
    # The route answers a freshly-read snapshot, so its own response is clean too — not only the
    # card the reconcile renders.
    assert [issue.title for issue in result.issues] == [WARN.title]
    assert result.status_reason is None
    assert result.status == EnvStatus.stopping  # the status word does not move: op=stop wins first


def test_kill_clears_the_recorded_error_too(tmp_path: Path) -> None:
    # Kill is Stop's escape hatch and shares its whole lifecycle, this clear included — its
    # docstring used to promise the opposite.
    h = _harness(tmp_path)
    env_id = h.service.create(REPO).env_id
    h.meta.append_issue(env_id, WARN)
    h.meta.append_issue(env_id, ERR)

    result = h.service.kill(env_id)

    assert h.meta.read(env_id).issues == [WARN]
    assert result.status_reason is None
    assert result.status == EnvStatus.stopped  # pod-less → stopped, and it reads clean


class KilledDuringCloneGit(WritingGit):
    """A git client whose clone is overtaken by a Kill and then fails — the production
    interleaving, not a contrived one: the reason to Kill a wedged `provisioning` env is usually a
    hanging clone, and a hang that ends in a `GitError` is how that incident ordinarily ends. It
    runs after rule 2's clear and before safe point 1, so the failure lands with nothing left to
    abort at."""

    def __init__(self, service: Any, env_id: str) -> None:
        super().__init__({"cwd": "DesignAssistant"})
        self._service = service
        self._env_id = env_id

    def clone_if_absent(self, url: str, dest: Any, ref: str | None = None) -> bool:
        self._service.kill(self._env_id)
        raise GitError("clone exploded")


def test_a_bringup_killed_mid_clone_records_nothing_behind_the_clear(tmp_path: Path) -> None:
    # CLEAR RULE 4's async half. The clear is a point-in-time write and the attempt it cancels runs
    # on for as long as its clone takes, so an attempt that fails after being superseded would
    # append its entry BEHIND the clear and leave the killed env carrying an `error` until the next
    # /start or /reset — the exact lifecycle #210 closed, re-opened by the Kill that closes it.
    h, env_id = _stopped_env(tmp_path)
    h.service._git = KilledDuringCloneGit(h.service, env_id)  # type: ignore[assignment]

    h.service.start(env_id)

    assert h.meta.read(env_id).issues == []  # the abandoned attempt recorded nothing…
    stopped = h.store.get(env_id)
    assert stopped.status == EnvStatus.stopped  # …so the killed env reads clean, entry and rider
    assert stopped.status_reason is None


def _lock_free_elsewhere(store: MetadataStore, env_id: str, timeout: float = 2.0) -> bool:
    """Whether ``env_id``'s metadata lock can be taken right now from a DIFFERENT thread. The
    store's lock is re-entrant, so a caller probing it on its own thread always succeeds."""
    taken = threading.Event()

    def probe() -> None:
        with store.locked(env_id):
            taken.set()

    thread = threading.Thread(target=probe)
    thread.start()
    free = taken.wait(timeout=timeout)
    thread.join(timeout=timeout)
    return free


def test_a_kill_cannot_land_between_the_supersede_check_and_the_append(tmp_path: Path) -> None:
    # CLEAR RULE 4's async half, ORDERED and not merely serialised (#533). The recorder is parked
    # where its two halves used to be separable — past the gate compare, before the append — and a
    # Kill is run against it: the Kill's op write blocks on the env lock the recorder now holds, so
    # its clear can no longer complete in that window and leave the killed env carrying the
    # abandoned attempt's error. Red before this phase, where the whole Kill ran in the gap.
    core = FakeCoreV1()
    executor = ThreadPoolExecutor(max_workers=2)
    try:
        h = _harness(tmp_path, git=WritingGit(fail=True), core=core, executor=executor)
        at_append = threading.Event()
        park = threading.Event()
        original_append = h.meta.append_issue

        def paused_append(env_id: str, issue: EnvIssue) -> Any:
            if issue.severity is IssueSeverity.error:
                at_append.set()
                park.wait(timeout=5)
            return original_append(env_id, issue)

        h.meta.append_issue = paused_append  # type: ignore[method-assign]

        env_id = h.service.create(REPO).env_id  # the bring-up fails on the pool and goes to record
        assert at_append.wait(timeout=5)

        killed = threading.Event()

        def kill() -> None:
            h.service.kill(env_id)
            killed.set()

        killer = threading.Thread(target=kill)
        killer.start()
        try:
            assert not killed.wait(timeout=0.3)  # blocked: the recorder holds the env lock
            assert h.meta.read(env_id).op == EnvOp.create  # not even the op write landed
        finally:
            park.set()
            killer.join(timeout=5)
        executor.shutdown(wait=True)

        assert h.meta.read(env_id).issues == []  # the Kill's clear ran BEHIND the append
        stopped = h.store.get(env_id)
        assert stopped.status == EnvStatus.stopped  # the killed env reads clean, entry and rider
        assert stopped.status_reason is None
    finally:
        executor.shutdown(wait=True)


def test_the_recorded_errors_reconcile_runs_outside_the_env_lock(tmp_path: Path) -> None:
    # §6.6: the compare moved inside the hold, the reconcile did NOT come with it — the env lock is
    # held across the store's own file IO and nothing else, or a reconciler-lock → store-lock cycle
    # opens. Probed from another thread, since the lock is re-entrant.
    h = _harness(tmp_path, git=WritingGit(fail=True))
    free_at_reconcile: list[bool] = []
    original_reconcile = h.reconciler.reconcile

    def reconcile_spy(env_id: str) -> None:
        free_at_reconcile.append(_lock_free_elsewhere(h.meta, env_id))
        original_reconcile(env_id)

    h.reconciler.reconcile = reconcile_spy  # type: ignore[method-assign]

    env_id = h.service.create(REPO).env_id  # inline: the bring-up fails, records, reconciles

    assert _recorded(h, env_id).title == "environment bring-up failed"
    assert free_at_reconcile and all(free_at_reconcile)


def test_a_failing_teardown_clears_the_bringups_recorded_error(tmp_path: Path) -> None:
    # The teardown clear's other consequence, asserted rather than left implicit: an env that
    # arrived in `error` from a failed bring-up and is then Deleted holds ONE entry — the teardown
    # failure. That matches what the operator saw before this task (the overwrite left exactly the
    # teardown error, and `status_reason` still resolves to it), so the card does not change.
    h = _harness(tmp_path, git=WritingGit(fail=True))
    env_id = h.service.create(REPO).env_id  # the bring-up fails and records
    assert h.meta.read(env_id).latest_error.title == "environment bring-up failed"
    h.k8s.wait_for_pod_gone = lambda _name: False  # type: ignore[method-assign]

    h.service.delete(env_id)

    issues = h.meta.read(env_id).issues
    assert [issue.title for issue in issues] == ["environment teardown failed"]


# --- slice 105: tunnel reservations — R4 recycle on start, §10b degrade, B5 delete order ---


def _reservation_file(h: Harness, env_id: str, payload: bytes = b'{"tunnel": "t"}') -> Path:
    """Persist a ``code_tunnel.json`` for ``env_id`` on the temp share — what a tunnel-running
    pod leaves in its ``.vscode-cli-data`` overlay."""
    path = h.reservations.reservation_path(env_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(payload)
    return path


def _stopped_holder(h: Harness, env_id: str, stopped_at: datetime, payload: bytes) -> Path:
    """A shut-down env holding a reservation: op=stop metadata with an explicit op_set_at."""
    meta = new_metadata(env_id, REPO, EnvOp.stop).model_copy(update={"op_set_at": stopped_at})
    h.meta.write(meta)
    return _reservation_file(h, env_id, payload)


def _cap_overrides(max_tunnels: int) -> dict[str, Any]:
    """Squeeze maxTunnels so a couple of seeded reservations reach the cap, and raise the node's
    env cap so the reservation-holding envs never trip admission (two independent caps). The
    deployment enables the tunnel: an env composed without one claims no slot at all (slice 171),
    so the funnel below only exists on a deployment that turned it on."""
    return {
        "codeTunnel": {"enabled": True},
        "maxTunnels": max_tunnels,
        "nodes": {"srvk8s4": {"maxEnvironments": 10}},
    }


def test_start_at_cap_recycles_the_oldest_stopped_reservation(tmp_path: Path) -> None:
    # R4 through the funnel: at the cap with two shut-down holders, a new start reclaims the
    # OLDEST op_set_at one (sidecar-unregister, then file delete) and the newer keeps its slot.
    h, env_id = _stopped_env(tmp_path, overrides=_cap_overrides(2))
    now = datetime.now(UTC)
    older = _stopped_holder(h, "pvginkel-older-aaaaaa", now - timedelta(hours=2), b'{"id": "old"}')
    newer = _stopped_holder(h, "pvginkel-newer-bbbbbb", now - timedelta(hours=1), b'{"id": "new"}')

    h.service.start(env_id)

    assert h.reclaim.calls == [b'{"id": "old"}']  # "deleted longest ago" loses its slot
    assert not older.exists() and newer.exists()
    assert not any(
        issue.severity is IssueSeverity.warning for issue in h.meta.read(env_id).issues
    )  # a slot was freed — no degrade


def test_start_reusing_its_own_reservation_needs_no_slot(tmp_path: Path) -> None:
    # A restart at the cap: the env's own persisted identity IS its slot (identity reuse) — no
    # recycle, no degrade, even though the ledger is full.
    h, env_id = _stopped_env(tmp_path, overrides=_cap_overrides(1))
    own = _reservation_file(h, env_id)

    h.service.start(env_id)

    assert h.reclaim.calls == [] and own.exists()
    assert not any(issue.severity is IssueSeverity.warning for issue in h.meta.read(env_id).issues)


def test_start_at_cap_with_no_stopped_holder_degrades_with_a_warning(tmp_path: Path) -> None:
    # §10b through the funnel: every reservation belongs to a live env → the start proceeds (no
    # refusal, no reclaim) and the ATTEMPT records a warning that survives its own success — the
    # rule-2 clear runs before the append, and the on-success clear drops errors only.
    h, env_id = _stopped_env(tmp_path, overrides=_cap_overrides(1))
    live_holder = "pvginkel-live-cccccc"
    h.meta.write(new_metadata(live_holder, REPO, EnvOp.start))
    held = _reservation_file(h, live_holder)

    result = h.service.start(env_id)

    assert result.status == EnvStatus.starting  # degrade, never refuse
    assert h.reclaim.calls == [] and held.exists()  # the live env keeps its reservation
    warnings = [i for i in h.meta.read(env_id).issues if i.severity is IssueSeverity.warning]
    assert [w.title for w in warnings] == ["no code-tunnel slot is available"]


def test_start_takes_no_slot_where_the_deployment_composes_no_tunnel(tmp_path: Path) -> None:
    # Slice 171 through the funnel: the tunnel switch is off (the SAMPLE_CONFIG default), so the
    # env is composed with no `codeTunnel` block, takes no slot, and — at the cap with only a live
    # holder — records no §10b degrade for a tunnel it was never going to get.
    h, env_id = _stopped_env(
        tmp_path, overrides={"maxTunnels": 1, "nodes": {"srvk8s4": {"maxEnvironments": 10}}}
    )
    live_holder = "pvginkel-live-cccccc"
    h.meta.write(new_metadata(live_holder, REPO, EnvOp.start))
    held = _reservation_file(h, live_holder)

    h.service.start(env_id)

    assert h.reclaim.calls == [] and held.exists()
    assert not any(issue.severity is IssueSeverity.warning for issue in h.meta.read(env_id).issues)


class OrderProbeReclaim(RecordingReclaimClient):
    """Records whether the env's metadata.json still existed when the sidecar was driven — the
    reclaim-before-wipe order probe (B5)."""

    def __init__(self) -> None:
        super().__init__()
        self.metadata_path: Path | None = None
        self.metadata_present_at_call: list[bool] = []

    def unregister(self, code_tunnel: bytes) -> bool:
        assert self.metadata_path is not None
        self.metadata_present_at_call.append(self.metadata_path.is_file())
        return super().unregister(code_tunnel)


def test_delete_reclaims_the_reservation_before_the_wipe(tmp_path: Path) -> None:
    # B5: the teardown reads + reclaims the identity BEFORE remove_env — once the folder is gone
    # there is no file left to ever unregister with.
    probe = OrderProbeReclaim()
    h = _harness(tmp_path, reclaim=probe)
    env_id = h.service.create(REPO).env_id
    probe.metadata_path = h.meta.metadata_path(env_id)
    _reservation_file(h, env_id, b'{"id": "doomed"}')

    h.service.delete(env_id)

    assert probe.calls == [b'{"id": "doomed"}']
    assert probe.metadata_present_at_call == [True]  # reclaim ran ahead of remove_env
    assert not h.meta.env_dir(env_id).exists()  # ...and the wipe still completed


def test_delete_proceeds_and_logs_loud_when_reclaim_fails(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    # A delete-time reclaim failure is the one miss the sweep cannot backstop (the file is about
    # to be wiped): the delete still goes through, and the orphaned slot is named at ERROR.
    h = _harness(tmp_path, reclaim=RecordingReclaimClient(ok=False))
    env_id = h.service.create(REPO).env_id
    _reservation_file(h, env_id)

    with caplog.at_level(logging.ERROR, logger="kubecoder_controller.environment_service"):
        h.service.delete(env_id)

    assert not h.meta.env_dir(env_id).exists()  # the delete still went through
    assert "could NOT be reclaimed" in caplog.text


def test_reset_reclaims_the_reservation_before_the_wipe(tmp_path: Path) -> None:
    # The identity file sits in the env folder a reset clears, and it is the controller's ledger,
    # not operator data: wiping it without unregistering leaks the slot on the account forever —
    # neither the reaper nor the sweep can act on a file that is gone.
    h, env_id = _stopped_env(tmp_path)
    path = _reservation_file(h, env_id, b'{"id": "reset"}')

    h.service.reset(env_id)

    assert h.reclaim.calls == [b'{"id": "reset"}']  # the sidecar saw the identity BEFORE the wipe
    assert not path.exists()  # ...and the wipe took it, so the freed slot is real


def test_reset_proceeds_and_logs_loud_when_reclaim_fails(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    # The delete path's accepted residual, on the other folder-wiping path: an unconfirmed
    # unregister never blocks the reset the operator asked for — the orphaned slot is named at
    # ERROR instead, and the reset is not recorded as a failed bring-up over it.
    h, env_id = _stopped_env(tmp_path, reclaim=RecordingReclaimClient(ok=False))
    path = _reservation_file(h, env_id)

    with caplog.at_level(logging.ERROR, logger="kubecoder_controller.environment_service"):
        h.service.reset(env_id)

    assert not path.exists()  # the wipe still ran
    assert _recorded(h, env_id) is None
    assert "could NOT be reclaimed" in caplog.text


def test_reset_at_cap_recycles_because_its_own_identity_is_gone(tmp_path: Path) -> None:
    # A reset's pod registers a BRAND-NEW tunnel — its identity went with the folder — so it needs
    # a slot like any start and takes the same R4 funnel: at the cap the oldest shut-down holder is
    # recycled for it. Skipping the hook was only ever sound while a reset preserved the identity.
    h, env_id = _stopped_env(tmp_path, overrides=_cap_overrides(1))
    own = _reservation_file(h, env_id, b'{"id": "mine"}')
    older = _stopped_holder(
        h, "pvginkel-older-aaaaaa", datetime.now(UTC) - timedelta(hours=2), b'{"id": "old"}'
    )

    h.service.reset(env_id)

    assert h.reclaim.calls == [b'{"id": "mine"}', b'{"id": "old"}']  # own first, then the recycle
    assert not own.exists() and not older.exists()


def test_reset_at_cap_with_no_stopped_holder_degrades_with_a_warning(tmp_path: Path) -> None:
    # §10b on the reset path: nothing recyclable → the reset still completes and the ATTEMPT
    # records the degrade, so it outlives both the rule-2 clear and the on-success error clear.
    h, env_id = _stopped_env(tmp_path, overrides=_cap_overrides(1))
    live_holder = "pvginkel-live-cccccc"
    h.meta.write(new_metadata(live_holder, REPO, EnvOp.start))
    held = _reservation_file(h, live_holder)

    h.service.reset(env_id)

    assert h.reclaim.calls == [] and held.exists()  # the live env keeps its reservation
    warnings = [i for i in h.meta.read(env_id).issues if i.severity is IssueSeverity.warning]
    assert [w.title for w in warnings] == ["no code-tunnel slot is available"]


def test_stop_and_kill_leave_the_reservation_for_the_reaper(tmp_path: Path) -> None:
    # Only the two folder-wiping paths (delete, reset) force-reclaim inline; stop and kill leave
    # the file (and the slot) to R2's delayed delete, which is what makes a quick restart reuse
    # the same tunnel id.
    h = _harness(tmp_path)
    env_id = h.service.create(REPO).env_id
    path = _reservation_file(h, env_id)

    h.service.stop(env_id)
    h.service.kill(env_id)

    assert h.reclaim.calls == [] and path.exists()


# --- slice 231 / D274: the bring-up composes facility images by digest -------------------------

_REGISTRY_OVERRIDES = {"digestRegistries": [{"host": "registry:5000", "plainHttp": True}]}
_DEV_IMAGE = SAMPLE_CONFIG["profiles"]["claude-dev"]["mainContainer"]["image"]
_LOCAL_HOME_IMAGE = SAMPLE_CONFIG["images"]["localHome"]
_POSTGRES_IMAGE = SAMPLE_CONFIG["services"]["postgres"]["container"]["image"]
_ESP_IDF_IMAGE = SAMPLE_CONFIG["toolchains"]["esp-idf"]["container"]["image"]
_INLINE_TOOL_IMAGE = "registry:5000/inline-tool:latest"
_FACILITY_MANIFEST = {
    "cwd": "DesignAssistant",
    "services": ["postgres"],
    "tools": [
        {"use": "esp-idf"},
        {"name": "inline", "image": _INLINE_TOOL_IMAGE, "resources": {"limits": {"memory": "1Gi"}}},
    ],
}
_FACILITY = (_DEV_IMAGE, _LOCAL_HOME_IMAGE, _POSTGRES_IMAGE, _ESP_IDF_IMAGE)
_SAMBA_IMAGE = SAMBA_CONFIG_BLOCK["image"]


def _at(ref: str, digest: str) -> str:
    return f"{ref.rsplit(':', 1)[0]}@{digest}"


def _digests(seed: str = "") -> dict[str, str]:
    return {ref: sample_digest(seed + ref) for ref in _FACILITY}


def _pod_containers(h: Harness, env_id: str) -> dict[str, dict]:
    spec = h.core.pods_named[env_id]["spec"]
    return {c["name"]: c for c in [*spec["containers"], *spec["initContainers"]]}


def _pod_image_volumes(h: Harness, env_id: str) -> dict[str, dict]:
    spec = h.core.pods_named[env_id]["spec"]
    return {v["name"]: v["image"] for v in spec["volumes"] if "image" in v}


def _registry_harness(
    tmp_path: Path, registry: FakeRegistry, manifest: Any = None, core: FakeCoreV1 | None = None
) -> Harness:
    return _harness(
        tmp_path,
        git=WritingGit(manifest or _FACILITY_MANIFEST),
        core=core,
        overrides=_REGISTRY_OVERRIDES,
        registry=registry,
    )


def test_a_bring_up_composes_facility_images_at_the_registrys_digests(tmp_path: Path) -> None:
    digests = _digests()
    registry = FakeRegistry(digests)
    h = _registry_harness(tmp_path, registry)

    env_id = h.service.create(REPO).env_id

    containers = _pod_containers(h, env_id)
    assert containers["dev"]["image"] == _at(_DEV_IMAGE, digests[_DEV_IMAGE])
    assert containers["home-seed"]["image"] == containers["dev"]["image"]
    assert containers["postgres"]["image"] == _at(_POSTGRES_IMAGE, digests[_POSTGRES_IMAGE])
    assert containers["esp-idf"]["image"] == _at(_ESP_IDF_IMAGE, digests[_ESP_IDF_IMAGE])
    for name in ("dev", "home-seed", "postgres", "esp-idf"):
        assert "imagePullPolicy" not in containers[name], name
    volumes = _pod_image_volumes(h, env_id)
    assert volumes["home-local"] == {
        "reference": _at(_LOCAL_HOME_IMAGE, digests[_LOCAL_HOME_IMAGE])
    }
    # Composed as written: the app's pins and the author's inline tool, though all three are on
    # the configured registry.
    assert volumes["worker"] == {"reference": SAMPLE_CONFIG["images"]["worker"]}
    assert volumes["vsix"] == {"reference": SAMPLE_CONFIG["images"]["vsix"]}
    assert containers["inline"]["image"] == _INLINE_TOOL_IMAGE
    # Each facility reference asked once, and nothing else.
    assert sorted(registry.asked()) == sorted(_FACILITY)
    assert _recorded(h, env_id) is None


def test_a_bring_up_runs_samba_at_its_pin_and_asks_no_registry_for_it(tmp_path: Path) -> None:
    # Samba's image is an app pin like the worker's: the registry would answer for it and the cache
    # holds a digest of it, and the bring-up uses neither. Its write drops the cached one.
    core = FakeCoreV1()
    cached = {_DEV_IMAGE: sample_digest("dev-then"), _SAMBA_IMAGE: sample_digest("samba-then")}
    core.config_maps[CACHE_CONFIG_MAP] = {"data": {CACHE_KEY: json.dumps(cached)}}
    registry = FakeRegistry({**_digests(), _SAMBA_IMAGE: sample_digest("samba-now")})
    h = _harness(
        tmp_path,
        git=WritingGit(_FACILITY_MANIFEST),
        core=core,
        overrides={**_REGISTRY_OVERRIDES, "samba": SAMBA_CONFIG_BLOCK},
        registry=registry,
    )

    env_id = h.service.create(REPO).env_id

    samba = _pod_containers(h, env_id)["samba"]
    assert samba["image"] == _SAMBA_IMAGE
    assert "imagePullPolicy" not in samba
    assert sorted(registry.asked()) == sorted(_FACILITY)
    assert json.loads(core.config_maps[CACHE_CONFIG_MAP]["data"][CACHE_KEY]) == _digests()


def test_a_rebuilt_tag_is_composed_at_its_new_digest_by_the_next_bring_up(tmp_path: Path) -> None:
    # Nothing is written to git and the running pod is left alone: the next bring-up asks afresh.
    registry = FakeRegistry(_digests("old"))
    h = _registry_harness(tmp_path, registry)
    env_id = h.service.create(REPO).env_id
    _running(h, env_id)
    rebuilt = sample_digest("rebuilt")
    registry.tags[_DEV_IMAGE] = rebuilt

    h.service.restart(env_id)

    assert _pod_containers(h, env_id)["dev"]["image"] == _at(_DEV_IMAGE, rebuilt)


def test_a_bring_up_with_the_registry_down_composes_the_cached_digest(tmp_path: Path) -> None:
    # The cache an earlier controller wrote is the ConfigMap, so a controller that starts while
    # the registry does not answer still composes what the node most likely holds.
    core = FakeCoreV1()
    cached = sample_digest("cached")
    core.config_maps[CACHE_CONFIG_MAP] = {"data": {CACHE_KEY: json.dumps({_DEV_IMAGE: cached})}}
    registry = FakeRegistry()
    registry.down = True
    h = _registry_harness(tmp_path, registry, core=core)

    env_id = h.service.create(REPO).env_id

    containers = _pod_containers(h, env_id)
    assert containers["dev"]["image"] == _at(_DEV_IMAGE, cached)
    assert "imagePullPolicy" not in containers["dev"]
    # No digest cached for the rest: as written, pulling Always — and the bring-up completes.
    assert containers["postgres"]["image"] == _POSTGRES_IMAGE
    assert containers["postgres"]["imagePullPolicy"] == "Always"
    assert _pod_image_volumes(h, env_id)["home-local"] == {
        "reference": _LOCAL_HOME_IMAGE,
        "pullPolicy": "Always",
    }
    assert _recorded(h, env_id) is None
    assert h.meta.read(env_id).mode is EnvMode.normal


def test_the_restart_candidate_contacts_no_registry(tmp_path: Path) -> None:
    # The throwaway validation compose resolves nothing: a restart asks the registry exactly what
    # its one bring-up does.
    registry = FakeRegistry(_digests())
    h = _registry_harness(tmp_path, registry)
    env_id = h.service.create(REPO).env_id
    _running(h, env_id)
    registry.requests.clear()

    h.service.restart(env_id)

    assert sorted(registry.asked()) == sorted(_FACILITY)


def test_the_manifest_check_contacts_no_registry(tmp_path: Path) -> None:
    registry = FakeRegistry(_digests())
    h = _registry_harness(tmp_path, registry)
    env_id = h.service.create(REPO).env_id
    registry.requests.clear()

    h.service.check_manifest(env_id, REPO, yaml.safe_dump(_FACILITY_MANIFEST))

    assert registry.asked() == []


def test_the_recovery_floor_is_composed_by_digest(tmp_path: Path) -> None:
    registry = FakeRegistry(_digests())
    h = _registry_harness(
        tmp_path, registry, manifest={"cwd": "DesignAssistant", "tools": [{"use": "ghost"}]}
    )

    env_id = h.service.create(REPO).env_id

    assert h.meta.read(env_id).mode is EnvMode.recovery
    assert _pod_containers(h, env_id)["dev"]["image"] == _at(_DEV_IMAGE, _digests()[_DEV_IMAGE])


def test_a_compose_time_refusal_resolves_the_floor_without_asking_again(tmp_path: Path) -> None:
    # compose() refuses a tool named after the reserved dev container only after the manifest's
    # images were resolved; the floor's are a subset, and none is asked a second time.
    manifest = {
        "cwd": "DesignAssistant",
        "tools": [
            {"name": "dev", "image": _INLINE_TOOL_IMAGE, "resources": {"limits": {"memory": "1Gi"}}}
        ],
    }
    registry = FakeRegistry(_digests())
    h = _registry_harness(tmp_path, registry, manifest=manifest)

    env_id = h.service.create(REPO).env_id

    assert h.meta.read(env_id).mode is EnvMode.recovery
    assert sorted(registry.asked()) == sorted([_DEV_IMAGE, _LOCAL_HOME_IMAGE])
    assert _pod_containers(h, env_id)["dev"]["image"] == _at(_DEV_IMAGE, _digests()[_DEV_IMAGE])


def test_with_no_registry_configured_a_bring_up_composes_as_written(tmp_path: Path) -> None:
    registry = FakeRegistry(_digests())
    h = _harness(tmp_path, git=WritingGit(_FACILITY_MANIFEST), registry=registry)

    env_id = h.service.create(REPO).env_id

    assert _pod_containers(h, env_id)["dev"]["image"] == _DEV_IMAGE
    assert registry.requests == []
    assert CACHE_CONFIG_MAP not in h.core.config_maps


# --- the managing client (slice 250) -------------------------------------------------------


def test_create_records_the_manager_it_is_handed_and_none_by_default(tmp_path: Path) -> None:
    h = _harness(tmp_path)

    managed = h.service.create(REPO, managed_by="pilot")
    unmanaged = h.service.create(REPO)

    assert managed.managed_by == "pilot"
    assert h.meta.read(managed.env_id).managed_by == "pilot"
    assert unmanaged.managed_by is None
    assert h.meta.read(unmanaged.env_id).managed_by is None


def test_the_manager_survives_restart_stop_start_rename_and_reset(tmp_path: Path) -> None:
    # V01: set once at create and kept by every write after it — each op below rewrites the record,
    # and the reset wipes the env's tree beside the metadata.json it keeps.
    h = _harness(tmp_path, git=WritingGit({"cwd": "DesignAssistant"}))
    env_id = h.service.create(REPO, managed_by="pilot").env_id
    _running(h, env_id)

    h.service.restart(env_id)
    h.service.stop(env_id)
    h.cache.set_pod(env_id, None)  # the watch saw the pod go: stopped
    h.service.start(env_id)
    _running(h, env_id)
    h.service.stop(env_id)
    h.cache.set_pod(env_id, None)
    h.meta.set_name(env_id, "Pilot · Spike")  # the rename's write (rename_service.py)
    assert h.store.get(env_id).status == EnvStatus.stopped
    h.service.reset(env_id)

    assert h.meta.read(env_id).managed_by == "pilot"
    assert h.store.get(env_id).managed_by == "pilot"


# --- a display name at create (slice 250) --------------------------------------------------


def _dev_env_vars(h: Harness, env_id: str) -> dict[str, dict]:
    return {var["name"]: var for var in _pod_containers(h, env_id)["dev"]["env"]}


def test_create_records_the_trimmed_name_from_the_first_write_and_the_pod_gets_it(
    tmp_path: Path,
) -> None:
    # V12: the name is on the record and the provisioning snapshot the route answers with, and the
    # first bring-up hands it to the pod as a rename's name would be.
    h = _harness(tmp_path)

    env = h.service.create(REPO, name="  Pilot · Spike  ")

    assert env.name == "Pilot · Spike"
    assert h.meta.read(env.env_id).name == "Pilot · Spike"
    assert _dev_env_vars(h, env.env_id)["KUBECODER_ENVIRONMENT_NAME"]["value"] == "Pilot · Spike"
    assert h.service.create(REPO, name="y" * 64).name == "y" * 64  # the rename's boundary


@pytest.mark.parametrize("name", [None, "", "   "], ids=["none", "empty", "blank"])
def test_create_with_no_name_or_a_blank_one_records_none(tmp_path: Path, name: str | None) -> None:
    h = _harness(tmp_path)

    env = h.service.create(REPO, name=name)

    assert env.name is None
    assert h.meta.read(env.env_id).name is None
    assert "KUBECODER_ENVIRONMENT_NAME" not in _dev_env_vars(h, env.env_id)


@pytest.mark.parametrize("name", ["x" * 65, "line\nbreak", "tab\there"])
def test_create_refuses_a_name_the_rename_refuses_and_creates_nothing(
    tmp_path: Path, name: str
) -> None:
    h = _harness(tmp_path)

    with pytest.raises(ProblemException) as exc:
        h.service.create(REPO, name=name)

    assert exc.value.problem.status == 422
    assert exc.value.problem.type == "validation-error"
    assert h.meta.list_env_ids() == []
    assert h.core.pods_named == {}


@pytest.mark.parametrize("name", ["SHARED", " shared ", "PVGINKEL-UNNAMED-ABCDEF"])
def test_create_refuses_a_name_another_env_displays_and_creates_nothing(
    tmp_path: Path, name: str
) -> None:
    # V12: the label is the other env's name, given at create here, or its env-id when it has none;
    # the match is case-insensitive.
    h = _harness(tmp_path)
    named = h.service.create(REPO, name="Shared").env_id
    h.meta.write(new_metadata("pvginkel-unnamed-abcdef", REPO, EnvOp.stop))
    before = set(h.meta.list_env_ids())

    with pytest.raises(ProblemException) as exc:
        h.service.create(REPO, name=name)

    assert exc.value.problem.status == 409
    assert exc.value.problem.type == "name-conflict"
    assert set(h.meta.list_env_ids()) == before
    assert set(h.core.pods_named) == {named}


def test_create_checks_the_name_after_the_repo_and_before_the_whitelist_and_admission(
    tmp_path: Path,
) -> None:
    # The validation order controller-api.md states: repo format, name format, whitelist, name
    # uniqueness, admission.
    h = _harness(tmp_path)

    def refusal(repo: str, name: str) -> tuple[str, str]:
        with pytest.raises(ProblemException) as exc:
            h.service.create(repo, name=name)
        return exc.value.problem.type, exc.value.problem.title

    assert refusal("not-a-repo", "x" * 65) == (
        "validation-error",
        "repo must be in 'owner/Name' form",
    )
    assert refusal("stranger/Repo", "x" * 65) == (
        "validation-error",
        "display name must be at most 64 characters",
    )
    # SAMPLE_CONFIG caps srvk8s4 at 2 envs; two provisioning envs fill it, one displaying "Taken".
    h.meta.write(new_metadata("pvginkel-x0-aaaaaa", REPO, EnvOp.create, name="Taken"))
    h.meta.write(new_metadata("pvginkel-x1-aaaaaa", REPO, EnvOp.create))
    assert refusal("stranger/Repo", "taken")[0] == "namespace-not-whitelisted"
    assert refusal(REPO, "taken")[0] == "name-conflict"
    assert refusal(REPO, "free")[0] == "admission-blocked"
