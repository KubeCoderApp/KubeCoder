"""SyncService orchestration (slice 006, D5/D6/D9; CT-01/02/03/06/07/09).

Driven through ``make_context`` + ``InlineExecutor`` (the full-sync stop→start runs
synchronously) + ``FakeCoreV1`` seeded via ``pods_named``/``services_named`` with the running
pod+Service, a ``sync_repo``-capable ``RecordingGit`` (per-repo scripted outcomes), and
``write_env`` for the env + on-disk manifest. No real git, cluster, or network.
"""

from __future__ import annotations

import copy
from typing import Any

import pytest

from kubecoder_contracts import (
    EnvStatus,
    Manifest,
    RepoSyncOutcome,
    RestartDeltaField,
    SyncMode,
)
from kubecoder_controller import naming
from kubecoder_controller.config import ControllerConfig, Settings
from kubecoder_controller.errors import ProblemException
from kubecoder_controller.gitclient import RepoSync
from kubecoder_controller.live import LivePod
from kubecoder_controller.metadata import MetadataStore
from kubecoder_controller.podcomposer import PodComposer

from .conftest import (
    SAMPLE_CONFIG,
    SAMPLE_MANIFEST,
    FakeCoreV1,
    RecordingGit,
    make_context,
    write_env,
)

ENV_ID = "pvginkel-da-abc"
REPO = "pvginkel/DesignAssistant"
CATALOG = "kubecoder-secret-catalog"


def _spy_chown(context) -> list[str]:
    """Record every ``chown_env_work`` call on the sync service's real ``StorageManager``
    (ownership can't be faked, so we assert the call shape). Returns the recording list."""
    recorded: list[str] = []
    storage = context.sync_service._storage
    original = storage.chown_env_work

    def spy(env_id: str) -> None:
        recorded.append(env_id)
        original(env_id)

    storage.chown_env_work = spy  # type: ignore[method-assign]
    return recorded


def _running_pod_for(manifest: dict[str, Any]) -> dict[str, Any]:
    """Compose the pod the cluster would be running for ``manifest`` (the running side)."""
    config = ControllerConfig.model_validate(SAMPLE_CONFIG)
    composer = PodComposer(config, "kubecoder-prd", CATALOG)
    composed = composer.compose(ENV_ID, REPO, Manifest.model_validate(manifest), "tok")
    return composed.pod, composed.service


def _make_running(
    config: ControllerConfig,
    settings: Settings,
    metadata_store: MetadataStore,
    *,
    on_disk: dict[str, Any],
    running_manifest: dict[str, Any] | None = None,
    git: RecordingGit | None = None,
    linger_delete_polls: int = 0,
):
    """Materialise a running env: on-disk manifest + a seeded running pod/Service composed
    from ``running_manifest`` (defaults to ``on_disk``, i.e. no restart-needed delta).

    ``linger_delete_polls`` opts the fake into the grace-period race: a pod delete leaves the
    same-named pod Terminating (recreate hits the "being deleted" 409) until that many polls."""
    write_env(metadata_store, ENV_ID, REPO, manifest=on_disk)
    core = FakeCoreV1(linger_delete_polls=linger_delete_polls)
    pod, service = _running_pod_for(running_manifest or on_disk)
    core.pods_named[ENV_ID] = pod
    if service is not None:
        core.services_named[ENV_ID] = service
    context = make_context(
        config, settings, metadata_store, core_v1=core, git=git or RecordingGit()
    )
    context.cache.set_pod(ENV_ID, LivePod(phase="Running", ready=True, node_name="srvk8s4"))
    return context, core


# --- safe-sync --------------------------------------------------------------------------


def test_safe_sync_no_delta_pulls_and_does_not_restart(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # TS-04-01: on-disk == running → repos pulled, restartNeeded empty, restartPerformed False,
    # no pod delete.
    context, core = _make_running(
        config, settings, metadata_store, on_disk=SAMPLE_MANIFEST
    )
    result = context.sync_service.sync(ENV_ID, SyncMode.safe_sync)

    assert result.mode == SyncMode.safe_sync
    assert result.restart_needed == []
    assert result.restart_performed is False
    assert {r.path for r in result.repos} == {"DesignAssistant"}
    assert all(r.outcome == RepoSyncOutcome.pulled for r in result.repos)
    assert ("pod", ENV_ID) not in core.deleted


def test_safe_sync_with_delta_is_fail_closed(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # TS-04-02 (CT-09): on-disk adds a port the running pod lacks → 409 restart-required,
    # NO git command ran, NO pod delete (zero mutation).
    on_disk = copy.deepcopy(SAMPLE_MANIFEST)
    on_disk["ports"] = [
        {"name": "web", "port": 5000, "type": "http"},
        {"name": "api", "port": 8080, "type": "http"},
    ]
    git = RecordingGit()
    context, core = _make_running(
        config,
        settings,
        metadata_store,
        on_disk=on_disk,
        running_manifest=SAMPLE_MANIFEST,
        git=git,
    )

    with pytest.raises(ProblemException) as exc:
        context.sync_service.sync(ENV_ID, SyncMode.safe_sync)

    assert exc.value.problem.status == 409
    assert exc.value.problem.type == "restart-required"
    assert RestartDeltaField.ports in exc.value.problem.restartNeeded
    assert git.syncs == []  # detect-before-pull: nothing pulled
    assert ("pod", ENV_ID) not in core.deleted


def test_safe_sync_tool_edit_reports_tools_delta(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # TS-08-01 (CT-10/11): a running env (pod carries the tool annotation) whose on-disk manifest
    # edits a tool's content → safe-sync 409 restart-required carrying `tools`, NOT `services`.
    tool = {
        "name": "buildtool",
        "image": "registry:5000/buildtool:latest",
        "resources": {"limits": {"memory": "1Gi"}},
    }
    running_manifest = copy.deepcopy(SAMPLE_MANIFEST)
    running_manifest["tools"] = [tool]
    on_disk = copy.deepcopy(running_manifest)
    on_disk["tools"] = [{**tool, "image": "registry:5000/buildtool:v2"}]  # edited tool content

    git = RecordingGit()
    context, core = _make_running(
        config,
        settings,
        metadata_store,
        on_disk=on_disk,
        running_manifest=running_manifest,
        git=git,
    )

    with pytest.raises(ProblemException) as exc:
        context.sync_service.sync(ENV_ID, SyncMode.safe_sync)

    assert exc.value.problem.status == 409
    assert exc.value.problem.type == "restart-required"
    assert RestartDeltaField.tools in exc.value.problem.restartNeeded
    assert RestartDeltaField.services not in exc.value.problem.restartNeeded
    assert git.syncs == []  # detect-before-pull


# --- partial-sync -----------------------------------------------------------------------


def test_partial_sync_pulls_and_returns_deltas_without_restart(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # TS-04-03 (CT-06/CT-07): deltas exist, partial-sync pulls + returns the deltas
    # detected-but-unapplied, restartPerformed False, no pod delete.
    on_disk = copy.deepcopy(SAMPLE_MANIFEST)
    on_disk["ports"] = [
        {"name": "web", "port": 5000, "type": "http"},
        {"name": "api", "port": 8080, "type": "http"},
    ]
    git = RecordingGit()
    context, core = _make_running(
        config,
        settings,
        metadata_store,
        on_disk=on_disk,
        running_manifest=SAMPLE_MANIFEST,
        git=git,
    )

    result = context.sync_service.sync(ENV_ID, SyncMode.partial_sync)

    assert result.mode == SyncMode.partial_sync
    assert RestartDeltaField.ports in result.restart_needed
    assert result.restart_performed is False
    assert git.syncs  # repos were pulled
    assert ("pod", ENV_ID) not in core.deleted


# --- full-sync --------------------------------------------------------------------------


def test_full_sync_pulls_then_restarts(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # TS-04-04 (CT-06): full-sync pulls THEN stop->start runs (InlineExecutor) → the pod is
    # deleted and recreated; restartPerformed True; restartNeeded carries the deltas.
    on_disk = copy.deepcopy(SAMPLE_MANIFEST)
    on_disk["ports"] = [
        {"name": "web", "port": 5000, "type": "http"},
        {"name": "api", "port": 8080, "type": "http"},
    ]
    git = RecordingGit()
    context, core = _make_running(
        config,
        settings,
        metadata_store,
        on_disk=on_disk,
        running_manifest=SAMPLE_MANIFEST,
        git=git,
    )

    result = context.sync_service.sync(ENV_ID, SyncMode.full_sync)

    assert result.mode == SyncMode.full_sync
    assert result.restart_performed is True
    assert RestartDeltaField.ports in result.restart_needed
    assert git.syncs  # repos pulled before the restart
    assert ("pod", ENV_ID) in core.deleted  # stop deleted the pod
    assert ENV_ID in core.pods_named  # start recreated it (inline bring-up)


def test_full_sync_restart_survives_lingering_delete(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # CT-06 / slice 006 LV-01 (#67): the stop deletes the pod but it lingers Terminating, so the
    # inline start's create_pod first hits the "object is being deleted" 409. The retry polls the
    # fake until the pod clears, then recreates — no 409 escapes, the pod is recreated, and the
    # env ends `running` (not `error`).
    on_disk = copy.deepcopy(SAMPLE_MANIFEST)
    on_disk["ports"] = [
        {"name": "web", "port": 5000, "type": "http"},
        {"name": "api", "port": 8080, "type": "http"},
    ]
    git = RecordingGit()
    context, core = _make_running(
        config,
        settings,
        metadata_store,
        on_disk=on_disk,
        running_manifest=SAMPLE_MANIFEST,
        git=git,
        linger_delete_polls=2,  # pod survives two read polls before it clears
    )

    result = context.sync_service.sync(ENV_ID, SyncMode.full_sync)

    assert result.restart_performed is True
    assert ("pod", ENV_ID) in core.deleted  # stop deleted the pod (then it lingered)
    assert ENV_ID in core.pods_named  # the retry recreated it after the linger cleared
    env = context.store.get(ENV_ID)
    assert env is not None
    assert env.status == EnvStatus.running  # not error — no 409 escaped _bring_up


def test_safe_and_partial_never_delete_the_pod(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # TS-04-05 (CT-06): neither safe-sync (no delta) nor partial-sync deletes the pod.
    context, core = _make_running(config, settings, metadata_store, on_disk=SAMPLE_MANIFEST)
    context.sync_service.sync(ENV_ID, SyncMode.safe_sync)
    context.sync_service.sync(ENV_ID, SyncMode.partial_sync)
    assert all(kind != "pod" or name != ENV_ID for kind, name in core.deleted)


# --- per-repo outcomes ------------------------------------------------------------------


def test_per_repo_skip_alongside_pull(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # TS-04-06 (CT-03): a dirty extra checkout is skipped-with-reason while the clean primary
    # is pulled; each keyed by its checkout path; one skip does not stop the other.
    on_disk = copy.deepcopy(SAMPLE_MANIFEST)
    on_disk["repos"] = [
        {"url": "https://github.com/pvginkel/Lib.git", "path": "Lib", "ref": "main"}
    ]
    git = RecordingGit(
        sync_outcomes={
            "Lib": RepoSync(RepoSyncOutcome.skipped, "uncommitted changes"),
        }
    )
    context, _ = _make_running(
        config,
        settings,
        metadata_store,
        on_disk=on_disk,
        running_manifest=on_disk,
        git=git,
    )

    result = context.sync_service.sync(ENV_ID, SyncMode.partial_sync)

    by_path = {r.path: r for r in result.repos}
    assert by_path["DesignAssistant"].outcome == RepoSyncOutcome.pulled
    assert by_path["Lib"].outcome == RepoSyncOutcome.skipped
    assert by_path["Lib"].reason == "uncommitted changes"


def test_absent_extra_repo_is_cloned(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # TS-04-09 (CT-02): a newly-declared extra repo (absent checkout) is reported `cloned`.
    on_disk = copy.deepcopy(SAMPLE_MANIFEST)
    on_disk["repos"] = [
        {"url": "https://github.com/pvginkel/Lib.git", "path": "Lib", "ref": "main"}
    ]
    git = RecordingGit(sync_outcomes={"Lib": RepoSync(RepoSyncOutcome.cloned)})
    context, _ = _make_running(
        config,
        settings,
        metadata_store,
        on_disk=on_disk,
        running_manifest=on_disk,
        git=git,
    )
    chowned = _spy_chown(context)

    result = context.sync_service.sync(ENV_ID, SyncMode.partial_sync)

    by_path = {r.path: r for r in result.repos}
    assert by_path["Lib"].outcome == RepoSyncOutcome.cloned
    # the sync-cloned extra is handed to the env uid (the work tree is chowned), as bring-up does
    assert chowned == [ENV_ID]


def test_plain_ff_sync_does_not_chown(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # An ff-sync where nothing was cloned (every checkout already env-owned) must NOT re-walk
    # the work tree: chown_env_work is gated strictly on a clone having happened.
    context, _ = _make_running(config, settings, metadata_store, on_disk=SAMPLE_MANIFEST)
    chowned = _spy_chown(context)

    result = context.sync_service.sync(ENV_ID, SyncMode.partial_sync)

    assert all(r.outcome != RepoSyncOutcome.cloned for r in result.repos)
    assert chowned == []


# --- resolution (D9) --------------------------------------------------------------------


def test_not_running_env_is_409_conflict(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # TS-04-07: an env that exists but is not running (no pod in cache) → 409 conflict.
    write_env(metadata_store, ENV_ID, REPO, manifest=SAMPLE_MANIFEST)
    context = make_context(config, settings, metadata_store, core_v1=FakeCoreV1())

    with pytest.raises(ProblemException) as exc:
        context.sync_service.sync(ENV_ID, SyncMode.safe_sync)

    assert exc.value.problem.status == 409
    assert exc.value.problem.type == "conflict"


def test_unknown_env_is_404(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # TS-04-08: an unknown env id → 404 not-found.
    context = make_context(config, settings, metadata_store, core_v1=FakeCoreV1())

    with pytest.raises(ProblemException) as exc:
        context.sync_service.sync("ghost", SyncMode.safe_sync)

    assert exc.value.problem.status == 404
    assert exc.value.problem.type == "not-found"


# --- reserved-name collision on the sync compose path (REQ-SYNC) ------------------------


def test_sync_reserved_name_collision_is_422(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # TS-04-01 (REQ-SYNC): the running side is composed from a CLEAN (non-colliding) manifest,
    # but the on-disk manifest now declares a tool named 'dev' (the SAMPLE_CONFIG dev-container
    # name). compose() on the candidate raises ManifestInvalid (the composer's reserved-name
    # guard), which the sync wrapper maps to a clean 422 validation_error — NOT a 500, and NOT
    # the contract validator (a tool-vs-service collision would fire at _read_manifest instead).
    on_disk = copy.deepcopy(SAMPLE_MANIFEST)
    on_disk["tools"] = [
        {
            "name": "dev",  # the SAMPLE_CONFIG dev-container name (a composer-reserved name)
            "image": "registry:5000/x:latest",
            "resources": {"limits": {"memory": "1Gi"}},
        }
    ]
    context, _ = _make_running(
        config,
        settings,
        metadata_store,
        on_disk=on_disk,
        running_manifest=SAMPLE_MANIFEST,  # clean, so the running pod composes at fixture setup
    )

    with pytest.raises(ProblemException) as exc:
        context.sync_service.sync(ENV_ID, SyncMode.safe_sync)

    assert exc.value.problem.status == 422
    assert exc.value.problem.type == "validation-error"


def test_sync_colliding_service_ports_is_422(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # CT-04: the running side composes from a clean manifest, but the on-disk manifest now emits a
    # colliding Service-port-name set (a 'dual-tcp' app port + a 'dual' tcp/udp app port both emit
    # 'dual-tcp'). compose() on the candidate raises ManifestInvalid (the composer's emitted-set
    # dedup), which the sync wrapper maps to a clean 422 validation_error — NOT a 500.
    on_disk = copy.deepcopy(SAMPLE_MANIFEST)
    on_disk["ports"] = [
        {"name": "dual-tcp", "port": 5000, "type": "tcp"},
        {"name": "dual", "port": 6000, "type": "tcp/udp"},
    ]
    context, _ = _make_running(
        config,
        settings,
        metadata_store,
        on_disk=on_disk,
        running_manifest=SAMPLE_MANIFEST,  # clean, so the running pod composes at fixture setup
    )

    with pytest.raises(ProblemException) as exc:
        context.sync_service.sync(ENV_ID, SyncMode.safe_sync)

    assert exc.value.problem.status == 422
    assert exc.value.problem.type == "validation-error"


# --- HTTPS edge-offload front-Service convergence on non-restarting sync (slice 026; TS-06)


def _front_services_for(manifest: dict[str, Any]) -> list[dict[str, Any]]:
    """The front Services PodComposer would compose for ``manifest`` (the running side)."""
    config = ControllerConfig.model_validate(SAMPLE_CONFIG)
    composer = PodComposer(config, "kubecoder-prd", CATALOG)
    composed = composer.compose(ENV_ID, REPO, Manifest.model_validate(manifest), "tok")
    return composed.front_services


def _seed_front_services(core: FakeCoreV1, manifest: dict[str, Any]) -> None:
    for front in _front_services_for(manifest):
        core.services_named[front["metadata"]["name"]] = front


def test_partial_sync_creates_front_service_for_offload_flip(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # TS-06-01: a running env whose on-disk manifest flips sslOffload ON for a port (no other
    # restart-worthy delta) → the front Service is created on partial-sync; NO stop()/start();
    # restartPerformed False.
    on_disk = copy.deepcopy(SAMPLE_MANIFEST)
    on_disk["ports"] = [{"name": "web", "port": 5000, "type": "http", "sslOffload": True}]
    running = copy.deepcopy(SAMPLE_MANIFEST)
    running["ports"] = [{"name": "web", "port": 5000, "type": "http"}]  # offload OFF
    context, core = _make_running(
        config, settings, metadata_store, on_disk=on_disk, running_manifest=running
    )
    front = naming.front_service_name(ENV_ID, "web")
    assert front not in core.services_named  # not present before sync

    result = context.sync_service.sync(ENV_ID, SyncMode.partial_sync)

    assert result.restart_performed is False
    assert ("pod", ENV_ID) not in core.deleted  # no restart
    assert front in core.services_named  # the front Service was created


def test_safe_sync_no_delta_deletes_front_service_on_offload_off(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # TS-06-02: a running env (front Service present) whose on-disk manifest flips offload OFF.
    # Offload is never a fingerprint member, so safe-sync sees NO delta → proceeds; the front
    # Service is deleted; no restart.
    running = copy.deepcopy(SAMPLE_MANIFEST)
    running["ports"] = [{"name": "web", "port": 5000, "type": "http", "sslOffload": True}]
    on_disk = copy.deepcopy(SAMPLE_MANIFEST)
    on_disk["ports"] = [{"name": "web", "port": 5000, "type": "http"}]  # offload OFF
    context, core = _make_running(
        config, settings, metadata_store, on_disk=on_disk, running_manifest=running
    )
    _seed_front_services(core, running)  # the env is running its offloaded front Service
    front = naming.front_service_name(ENV_ID, "web")
    assert front in core.services_named

    result = context.sync_service.sync(ENV_ID, SyncMode.safe_sync)

    assert result.restart_needed == []  # offload is never a fingerprint member
    assert result.restart_performed is False
    assert ("pod", ENV_ID) not in core.deleted  # no restart
    assert front not in core.services_named  # the front Service was deleted
    assert ("service", front) in core.deleted


def test_safe_sync_blocked_by_real_delta_applies_no_front_service_change(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # TS-06-03: a running env with a GENUINE restart-worthy delta (an added container port) AND an
    # offload flip → 409 restart-required is raised BEFORE any front-Service reconcile; the front
    # Services are unchanged (nothing applied), and no pull ran.
    running = copy.deepcopy(SAMPLE_MANIFEST)
    running["ports"] = [{"name": "web", "port": 5000, "type": "http"}]
    on_disk = copy.deepcopy(SAMPLE_MANIFEST)
    on_disk["ports"] = [
        {"name": "web", "port": 5000, "type": "http", "sslOffload": True},  # offload flip
        {"name": "api", "port": 8080, "type": "http"},  # genuine restart-worthy port add
    ]
    git = RecordingGit()
    context, core = _make_running(
        config, settings, metadata_store, on_disk=on_disk, running_manifest=running, git=git
    )
    front = naming.front_service_name(ENV_ID, "web")

    with pytest.raises(ProblemException) as exc:
        context.sync_service.sync(ENV_ID, SyncMode.safe_sync)

    assert exc.value.problem.status == 409
    assert exc.value.problem.type == "restart-required"
    assert RestartDeltaField.ports in exc.value.problem.restartNeeded
    assert git.syncs == []  # nothing pulled
    assert front not in core.services_named  # no front Service created
    assert ("pod", ENV_ID) not in core.deleted
