"""SyncService orchestration (slice 006/030, D5/D6/D9; CT-01/02/03/04/05).

Driven through ``make_context`` + ``InlineExecutor`` (the full-sync stop→start runs
synchronously) + ``FakeCoreV1`` seeded via ``pods_named``/``services_named`` with the running
pod+Service, a light-touch ``RecordingGit`` (``sync_repo`` clones only the ``absent`` targets,
leaving present ones untouched), and ``write_env`` for the env + on-disk manifest. No real git,
cluster, or network.
"""

from __future__ import annotations

import copy
from typing import Any

import pytest

from kubecoder_contracts import (
    EnvIssue,
    EnvMode,
    EnvStatus,
    IssueSeverity,
    Manifest,
    RepoSyncOutcome,
    SyncMode,
)
from kubecoder_controller import naming
from kubecoder_controller.config import ControllerConfig, Settings
from kubecoder_controller.constants import DEPLOYMENT_ID_ANNOTATION
from kubecoder_controller.errors import ProblemException
from kubecoder_controller.live import LivePod
from kubecoder_controller.metadata import MetadataStore
from kubecoder_controller.podcomposer import (
    CATALOG_UNAVAILABLE_TITLE,
    PodComposer,
    degrade_catalog_names,
)

from .conftest import (
    CATALOG_SECRET_NAME,
    SAMPLE_CONFIG,
    SAMPLE_DEPLOYMENT_ID,
    SAMPLE_MANIFEST,
    FakeCoreV1,
    RecordingGit,
    fake_secret_catalog,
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


def _running_pod_for(
    manifest: dict[str, Any], deployment_id: str = SAMPLE_DEPLOYMENT_ID
) -> dict[str, Any]:
    """Compose the pod the cluster would be running for ``manifest`` (the running side).

    ``deployment_id`` defaults to the one the context's composer stamps; an OLDER id models the
    post-deploy world — a pod composed by the previous deployment, still running (slice 083)."""
    config = ControllerConfig.model_validate(SAMPLE_CONFIG)
    composer = PodComposer(config, "kubecoder-prd", fake_secret_catalog(), deployment_id)
    composed = composer.compose(
        ENV_ID,
        REPO,
        Manifest.model_validate(manifest),
        "tok",
        f"{ENV_ID}.self-tok",
        None,
        catalog_names=composer.catalog_names(),
    )
    return composed.pod, composed.service


def _make_running(
    config: ControllerConfig,
    settings: Settings,
    metadata_store: MetadataStore,
    *,
    on_disk: dict[str, Any],
    running_manifest: dict[str, Any] | None = None,
    running_deployment_id: str = SAMPLE_DEPLOYMENT_ID,
    git: RecordingGit | None = None,
    linger_delete_polls: int = 0,
):
    """Materialise a running env: on-disk manifest + a seeded running pod/Service composed
    from ``running_manifest`` (defaults to ``on_disk``, i.e. no restart-needed delta).

    ``linger_delete_polls`` opts the fake into the grace-period race: a pod delete leaves the
    same-named pod Terminating (recreate hits the "being deleted" 409) until that many polls."""
    write_env(metadata_store, ENV_ID, REPO, manifest=on_disk)
    core = FakeCoreV1(linger_delete_polls=linger_delete_polls)
    pod, service = _running_pod_for(running_manifest or on_disk, running_deployment_id)
    core.pods_named[ENV_ID] = pod
    if service is not None:
        core.services_named[ENV_ID] = service
    context = make_context(
        config, settings, metadata_store, core_v1=core, git=git or RecordingGit()
    )
    context.cache.set_pod(ENV_ID, LivePod(phase="Running", ready=True, node_name="srvk8s4"))
    return context, core


# --- safe-sync --------------------------------------------------------------------------


def test_sync_present_repos_are_not_pulled_or_reported(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # TS-02-01 (CT-01): a running env whose primary is already present on disk → the present
    # repo is never cloned and is OMITTED from SyncResult.repos; no restart, no pod delete. The
    # default RecordingGit treats every target as present (it clones nothing).
    git = RecordingGit()  # nothing absent → every checkout is present, nothing cloned
    context, core = _make_running(
        config, settings, metadata_store, on_disk=SAMPLE_MANIFEST, git=git
    )
    # A sentinel in the present primary checkout: it must survive the sync untouched (the
    # byte-for-byte proxy at the unit layer, alongside the no-clone assertion — m1).
    primary = metadata_store.env_dir(ENV_ID) / "work" / "DesignAssistant"
    (primary / "in-flight.txt").write_text("uncommitted work", encoding="utf-8")

    result = context.sync_service.sync(ENV_ID, SyncMode.safe_sync)

    assert result.mode == SyncMode.safe_sync
    assert result.restart_reason is None
    assert result.restart_performed is False
    assert result.repos == []  # present repos omitted entirely (light touch)
    assert git.syncs == []  # no clone happened for a present checkout
    assert (primary / "in-flight.txt").read_text(encoding="utf-8") == "uncommitted work"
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
    assert "the exposed ports" in exc.value.problem.restartReason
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
    assert "the tool sidecars" in exc.value.problem.restartReason
    assert "the service sidecars" not in exc.value.problem.restartReason
    assert git.syncs == []  # detect-before-pull


# --- partial-sync -----------------------------------------------------------------------


def test_partial_sync_returns_deltas_without_restart(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # TS-02-06 (CT-04): deltas exist, partial-sync returns the deltas detected-but-unapplied,
    # restartPerformed False, no pod delete; the present repos are not pulled (no clone ran).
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
    assert "the exposed ports" in result.restart_reason
    assert result.restart_performed is False
    assert git.syncs == []  # present checkout never pulled (light touch)
    assert ("pod", ENV_ID) not in core.deleted


# --- full-sync --------------------------------------------------------------------------


def test_full_sync_restarts(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # TS-02-07 (CT-04): full-sync triggers stop->start (InlineExecutor) → the pod is deleted and
    # recreated; restartPerformed True; the reason still states what needed one. No pull happened.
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
    assert "the exposed ports" in result.restart_reason
    assert git.syncs == []  # present checkouts never pulled, even on a full-sync restart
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


def test_absent_extra_repo_is_cloned(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # TS-02-02 (CT-02): a newly-declared extra repo (absent checkout, "Lib") is cloned and ONLY
    # it — the present primary is not cloned/reported — reported `cloned`, and the work tree is
    # chowned because a clone happened.
    on_disk = copy.deepcopy(SAMPLE_MANIFEST)
    on_disk["repos"] = [
        {"url": "https://github.com/pvginkel/Lib.git", "path": "Lib", "ref": "main"}
    ]
    git = RecordingGit(absent={"Lib"})  # only Lib is missing on disk → only Lib is cloned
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

    assert [r.path for r in result.repos] == ["Lib"]  # only the cloned extra is reported
    assert result.repos[0].outcome == RepoSyncOutcome.cloned
    # the sync-cloned extra is handed to the env uid (the work tree is chowned), as bring-up does
    assert chowned == [ENV_ID]


def test_sync_does_not_delete_dropped_repo(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # TS-02-03 (CT-03): an extra ("Lib") present on disk is then DROPPED from the on-disk
    # manifest; after sync its checkout still exists on disk, no delete is issued for it, and it
    # is not in SyncResult.repos (it is simply not a target any more).
    on_disk = copy.deepcopy(SAMPLE_MANIFEST)  # NO repos declared → Lib is dropped
    git = RecordingGit()  # every present target is left untouched
    context, core = _make_running(
        config,
        settings,
        metadata_store,
        on_disk=on_disk,
        running_manifest=on_disk,
        git=git,
    )
    # Seed the dropped extra's checkout on disk (present before the sync).
    dropped = metadata_store.env_dir(ENV_ID) / "work" / "Lib"
    (dropped / ".git").mkdir(parents=True)
    (dropped / "keep.txt").write_text("not deleted", encoding="utf-8")

    result = context.sync_service.sync(ENV_ID, SyncMode.partial_sync)

    assert dropped.is_dir()  # the dropped checkout is left in place
    assert (dropped / "keep.txt").read_text(encoding="utf-8") == "not deleted"
    assert result.repos == []  # nothing cloned; the dropped repo is not reported
    assert ("service", "Lib") not in core.deleted
    assert git.syncs == []


def test_present_only_sync_does_not_chown(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # TS-02-04 (CT-01): a sync where every checkout is already present (nothing cloned) must NOT
    # re-walk the work tree: chown_env_work is gated strictly on a clone having happened.
    context, _ = _make_running(config, settings, metadata_store, on_disk=SAMPLE_MANIFEST)
    chowned = _spy_chown(context)

    result = context.sync_service.sync(ENV_ID, SyncMode.partial_sync)

    assert result.repos == []  # no RepoSyncResult with outcome=cloned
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


def test_sync_invalid_home_overlay_is_422(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # TS-SYN-04 (F4, D096): the running side composes from a clean manifest, but the on-disk
    # manifest now declares a STILL-rejected cross-tier home overlay ('cache' — the
    # alternate-dotting bypass of the system .cache; 'npm-global' stopped colliding when
    # .npm-global left the system list, slice 116). compose() on the candidate raises
    # ManifestInvalid (validate_home_overlays in _pod), which the sync wrapper maps to a clean
    # 422 — the guard surfaces, no ensure_env call.
    on_disk = copy.deepcopy(SAMPLE_MANIFEST)
    on_disk["homeOverlays"] = ["cache"]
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


def test_sync_extra_on_primary_repo_path_is_422(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # slice 130: the running side composes from a clean manifest, but the on-disk one now lands an
    # extra in the primary repo's own checkout dir (REPO -> 'DesignAssistant'). compose() refuses
    # the candidate, so the edit comes back as a clean 422 instead of a pod whose shared mount
    # overmounts the primary checkout.
    on_disk = copy.deepcopy(SAMPLE_MANIFEST)
    on_disk["repos"] = [
        {"url": "https://github.com/netide/Thing.git", "path": "DesignAssistant", "shared": True}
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
    assert "primary repo's checkout directory" in exc.value.problem.detail


def test_sync_toolchain_selector_composes_candidate(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # TS-SYN-01 (slice 054): a sync of a manifest selecting a valid toolchain composes a candidate
    # carrying the toolchain sidecar (compose->_pod, no provisioning). A toolchain-overlay edit is a
    # restart-needed delta vs the clean running side, so safe-sync returns 409 restart-required —
    # which proves the candidate composed cleanly (no 422, no 500) with the toolchain in it.
    on_disk = copy.deepcopy(SAMPLE_MANIFEST)
    on_disk["tools"] = [{"use": "esp-idf"}]
    context, _ = _make_running(
        config,
        settings,
        metadata_store,
        on_disk=on_disk,
        running_manifest=SAMPLE_MANIFEST,  # clean (no toolchain) running side → a real delta
    )

    with pytest.raises(ProblemException) as exc:
        context.sync_service.sync(ENV_ID, SyncMode.safe_sync)

    assert exc.value.problem.status == 409
    assert exc.value.problem.type == "restart-required"


def test_sync_unknown_toolchain_use_composes_a_degraded_candidate(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # TS-SYN-02 (CT-14), inverted by slice 099 (qa_log A9). The sync no longer refuses — but what
    # this test is really for is the KeyError hazard the drop creates, and the sync seam is where
    # that failure is worst. Four composition sites index the resolved {use: ToolchainConfig} map
    # from a loop over the tools entries; if the drop reached the map but not the loop, each raises
    # a raw KeyError, and sync_service maps only ManifestInvalid and CatalogUnavailable — so it
    # would escape to Starlette as a plain 500, not even problem+json.
    #
    # The manifest mixes a SURVIVING selector with a dropped one deliberately: that is what makes
    # the resolved map non-empty, so a loop still yielding the dropped name would really index a map
    # that really lacks it. A manifest of nothing but dropped selectors composes to an empty map and
    # would not exercise the mismatch at all. The running side is clean, so the surviving toolchain
    # is a genuine fingerprint delta and the answer is 409 — reachable only by composing the
    # candidate all the way through, which is what proves no site blew up on the way.
    on_disk = copy.deepcopy(SAMPLE_MANIFEST)
    on_disk["tools"] = [{"use": "esp-idf"}, {"use": "ghost"}]
    context, _ = _make_running(
        config,
        settings,
        metadata_store,
        on_disk=on_disk,
        running_manifest=SAMPLE_MANIFEST,
    )

    with pytest.raises(ProblemException) as exc:
        context.sync_service.sync(ENV_ID, SyncMode.safe_sync)

    assert exc.value.problem.status == 409
    assert exc.value.problem.type == "restart-required"


def test_sync_records_no_toolchain_drop_on_the_environments_issue_list(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # CT-16 on the TOOLCHAIN path, which is this task's own instance of it rather than a duplicate
    # of the secret-based test below. That one exercises a name decided ONCE inside compose(); the
    # toolchain is decided in _catalog_tools, reached ten or more times per composition and more
    # often on create than on sync. "The candidate files nothing" therefore has to be asserted
    # separately here — a seam that filed once per decision would pass the secret test and fail
    # this one ten times over.
    #
    # A sentinel entry is seeded first so "unchanged" is a real claim and not `[] == []`.
    on_disk = copy.deepcopy(SAMPLE_MANIFEST)
    on_disk["tools"] = [{"use": "ghost"}]
    context, _ = _make_running(config, settings, metadata_store, on_disk=on_disk)
    sentinel = EnvIssue(severity=IssueSeverity.warning, title="from the last bring-up")
    metadata_store.append_issue(ENV_ID, sentinel)

    context.sync_service.sync(ENV_ID, SyncMode.safe_sync)

    meta = metadata_store.read(ENV_ID)
    assert meta is not None
    assert meta.issues == [sentinel]


def test_sync_manifest_vs_toolchain_overlay_collision_is_422(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # TS-SYN-03 (CT-05): a manifest-vs-toolchain derived-name collision on sync (manifest 'gradle' +
    # the toolchain's '.gradle' both derive home-gradle) is a clean 422 at the admission seam.
    config_dict = copy.deepcopy(SAMPLE_CONFIG)
    config_dict["toolchains"]["esp-idf"]["homeOverlays"] = [".gradle"]
    collided_config = ControllerConfig.model_validate(config_dict)
    on_disk = copy.deepcopy(SAMPLE_MANIFEST)
    on_disk["tools"] = [{"use": "esp-idf"}]
    on_disk["homeOverlays"] = ["gradle"]
    context, _ = _make_running(
        collided_config,
        settings,
        metadata_store,
        on_disk=on_disk,
        running_manifest=SAMPLE_MANIFEST,
    )

    with pytest.raises(ProblemException) as exc:
        context.sync_service.sync(ENV_ID, SyncMode.safe_sync)

    assert exc.value.problem.status == 422
    assert exc.value.problem.type == "validation-error"


# --- the catalog-backed manifest names at the sync seam (slice 099) --------------------------
# These asserted a 422 until slice 099. The sync now succeeds — but the REGRESSION they were
# written for is sharper than before, not retired: the ConfigMap and Service builders dereference
# config.services[...] as kwargs that evaluate before _pod's, so a drop applied any later than
# compose()'s head is still a raw KeyError, and sync_service maps nothing but ManifestInvalid and
# CatalogUnavailable — an unhandled 500, not even problem+json.


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("profile", "ghost-profile"),
        ("services", ["ghost-service"]),
        ("secrets", {"OPENAI_API_KEY": "ghost-key"}),
    ],
)
def test_sync_unknown_catalog_name_composes_a_degraded_candidate(
    config: ControllerConfig,
    settings: Settings,
    metadata_store: MetadataStore,
    key: str,
    value: Any,
) -> None:
    # TS-SYN-05, inverted. The environment is running on the broken manifest (it was brought up
    # degraded, which is now what happens), and syncs it. The candidate composes around the unknown
    # name and the sync answers normally. The 200 is half the point — the other half is that this is
    # the placement test: a 500 here means the drop landed after a dereference.
    on_disk = copy.deepcopy(SAMPLE_MANIFEST)
    on_disk[key] = value
    context, _ = _make_running(config, settings, metadata_store, on_disk=on_disk)

    result = context.sync_service.sync(ENV_ID, SyncMode.safe_sync)

    assert result.mode == SyncMode.safe_sync
    # qa_log A6 / CT-20: SyncResult gains NOTHING from this slice. The omission is visible on the
    # environment and nowhere else, so a `kc env sync` user has to look at the env card. Asserted
    # against the model's field set, because "carries no hint" is only meaningful as a whole-shape
    # claim — a per-field check would miss a field added next to the ones named here.
    assert set(type(result).model_fields) == {
        "mode",
        "repos",
        "restart_reason",
        "restart_performed",
    }


def test_sync_records_nothing_on_the_environments_issue_list(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # CT-16, THE SYNC-CANDIDATE TRAP, and the assertion no other test in this slice would fail on.
    # A degrade that records from inside compose() records on the sync path too — where it is wrong
    # twice over: the candidate builds no pod, so the list would claim a startup outcome that never
    # happened, and slice 103 clears the list at BRING-UP, not at sync, so the entry would sit there
    # describing nothing until the next actual start.
    #
    # A sentinel entry is seeded first so "unchanged" is a real claim and not `[] == []`.
    on_disk = copy.deepcopy(SAMPLE_MANIFEST)
    on_disk["secrets"] = {"GHOST": "ghost-key"}
    context, _ = _make_running(config, settings, metadata_store, on_disk=on_disk)
    sentinel = EnvIssue(severity=IssueSeverity.warning, title="from the last bring-up")
    metadata_store.append_issue(ENV_ID, sentinel)

    context.sync_service.sync(ENV_ID, SyncMode.safe_sync)

    meta = metadata_store.read(ENV_ID)
    assert meta is not None
    assert meta.issues == [sentinel]


def test_sync_of_an_env_brought_up_degraded_leaves_the_warning_that_names_the_typo(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # The other side of the test above, and the case the no-delta rule is most often read wrongly
    # for. "A sync tells you nothing about the typo" is a claim about the SYNC, never about the
    # list: an environment brought up with the typo ALREADY present was composed degraded around
    # it, so re-syncing that same manifest is squarely the no-delta class (no restart reason,
    # 200) while the list still carries that bring-up's warning, naming the very name the sync is
    # silent about. A `200` is therefore not evidence that the list is silent too.
    #
    # The mode here is deliberate and load-bearing: "the sync is silent" is true of safe-sync and
    # partial-sync, which build no pod. A FULL-sync restarts regardless and rewrites the list —
    # test_full_sync_of_a_no_delta_typo_files_the_warning_through_its_restart, below.
    #
    # The seeded entries are the PRODUCTION wording, taken from the same degrade_catalog_names call
    # compose() makes rather than a literal, because what they stand in for is the degraded
    # bring-up this harness does not drive. That a real _bring_up of such a manifest files exactly
    # these, and that they survive its success, is test_environment_service's
    # test_a_degrade_warning_survives_a_successful_bring_up.
    on_disk = copy.deepcopy(SAMPLE_MANIFEST)
    on_disk["secrets"] = {**SAMPLE_MANIFEST["secrets"], "GHOST_VAR": "ghost-key"}
    context, _ = _make_running(config, settings, metadata_store, on_disk=on_disk)
    filed = degrade_catalog_names(
        Manifest.model_validate(on_disk),
        config,
        fake_secret_catalog().names(),
        catalog_secret_name=CATALOG_SECRET_NAME,
    ).issues
    assert len(filed) == 1
    metadata_store.append_issue(ENV_ID, filed[0])

    result = context.sync_service.sync(ENV_ID, SyncMode.safe_sync)

    assert result.restart_reason is None  # the no-delta class: the pod already runs the degrade
    meta = metadata_store.read(ENV_ID)
    assert meta is not None
    assert meta.issues == filed  # the sync neither added to the list nor cleared it...
    assert "GHOST_VAR" in meta.issues[0].title  # ...and what is on it NAMES the mistyped entry


def test_full_sync_of_a_no_delta_typo_files_the_warning_through_its_restart(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # THE MODE DIMENSION of the two tests above, and what stops "this sync tells you nothing about
    # this typo" being read as a rule about every sync. A full-sync restarts UNCONDITIONALLY — its
    # branch in SyncService.sync is not gated on the restart reason, unlike the safe-sync 409 —
    # and that stop -> start is a REAL bring-up: start() clears the issue list at the entry point
    # and _bring_up's own compose re-files whatever it degrades. So on precisely the scenario the
    # safe-sync tests leave silent — a no-delta typo added since the last bring-up — a full-sync
    # takes the list from "nothing on it names the typo" to "the warning names it", inside the sync
    # call rather than at some later bring-up.
    #
    # CT-16 is NOT at risk here: the candidate composition still files nothing (the test above pins
    # that). What files here is the genuine _bring_up the restart initiated, which is the one route
    # that may — the pod really was recomposed around the dropped name.
    on_disk = copy.deepcopy(SAMPLE_MANIFEST)
    on_disk["secrets"] = {**SAMPLE_MANIFEST["secrets"], "GHOST_VAR": "ghost-key"}
    context, _ = _make_running(
        config, settings, metadata_store, on_disk=on_disk, running_manifest=SAMPLE_MANIFEST
    )
    # An entry from the previous bring-up, so "the restart REBUILT this list" is a real claim and
    # not an append onto an empty one.
    stale = EnvIssue(severity=IssueSeverity.warning, title="from the last bring-up")
    metadata_store.append_issue(ENV_ID, stale)

    result = context.sync_service.sync(ENV_ID, SyncMode.full_sync)

    # Squarely the no-delta class — dropping the mistyped name lands back on what the pod runs —
    # and the full-sync restarts regardless, which is the whole point.
    assert result.restart_reason is None
    assert result.restart_performed is True

    expected = degrade_catalog_names(
        Manifest.model_validate(on_disk),
        config,
        fake_secret_catalog().names(),
        catalog_secret_name=CATALOG_SECRET_NAME,
    ).issues
    meta = metadata_store.read(ENV_ID)
    assert meta is not None
    # Compared on content, not identity: `time` is stamped at compose, so the entries the restart
    # filed carry their own. The stale entry is GONE — cleared by the restart, not appended past.
    assert [(i.severity, i.title, i.detail) for i in meta.issues] == [
        (i.severity, i.title, i.detail) for i in expected
    ]
    assert "GHOST_VAR" in meta.issues[0].title


def test_sync_of_a_newly_broken_name_reports_restart_required_not_a_warning(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # CT-19, recorded so a reviewer meeting this in a test does not read it as a defect. A degrade
    # changes the composed pod, so on an env whose RUNNING pod was composed from a clean manifest
    # the candidate genuinely differs and the existing fingerprint machinery reports
    # restart_required. That is sync doing its job — it is NOT one of this slice's warnings, nothing
    # here suppresses or duplicates it, and it is emphatically not the 422 this used to be.
    on_disk = copy.deepcopy(SAMPLE_MANIFEST)
    on_disk["services"] = ["ghost-service"]
    context, _ = _make_running(
        config,
        settings,
        metadata_store,
        on_disk=on_disk,
        running_manifest=SAMPLE_MANIFEST,  # clean, so the running pod carries the real services
    )

    with pytest.raises(ProblemException) as exc:
        context.sync_service.sync(ENV_ID, SyncMode.safe_sync)

    assert exc.value.problem.status == 409
    assert exc.value.problem.type == "restart-required"
    assert "the service sidecars" in exc.value.problem.restartReason
    meta = metadata_store.read(ENV_ID)
    assert meta is not None and meta.issues == []  # and still nothing recorded from a sync


@pytest.mark.parametrize(
    ("key", "value", "running_edit"),
    [
        # A secrets entry ADDED and mistyped: the var was never in the running dev container, and
        # degrading omits it, so _secrets yields the same tuple on both sides.
        ("secrets", {**SAMPLE_MANIFEST["secrets"], "GHOST_VAR": "ghost-key"}, None),
        # A services entry ADDED and mistyped: dropped, so the composed sidecar set is unchanged.
        ("services", [*SAMPLE_MANIFEST["services"], "ghost-service"], None),
        # A profile named for the FIRST time and mistyped, on an env already running the default:
        # substituted back to that same default, so the dev container is unchanged.
        ("profile", "ghost-profile", "profile"),
        # The counterexample that keeps the three rows above from being read as "no delta ⟺ the
        # name is new". Here the name is BROKEN, not added: SAMPLE_MANIFEST names the deployment
        # default explicitly, so the running pod really was composed from the name being mistyped —
        # and there is STILL no delta, because the substitution lands back on that same default.
        # "Did you break a name the running pod was composed from" is therefore not a proxy for the
        # delta rule; only "does the degrade change the composed pod" is.
        ("profile", f"{SAMPLE_MANIFEST['profile']}-typo", None),
    ],
)
def test_sync_of_a_degrade_that_reproduces_the_running_pod_sees_no_delta(
    config: ControllerConfig,
    settings: Settings,
    metadata_store: MetadataStore,
    key: str,
    value: Any,
    running_edit: str | None,
) -> None:
    # The COMPANION to the test above, and the one that keeps its sibling from being read as the
    # general rule. Whether a sync answers 409 or 200 turns on ONE thing: whether the degrade
    # reproduces the RUNNING composition. It does not turn on whether the mistyped name is newly
    # added (rows 1-3) or was one the running pod was genuinely composed from (row 4) — the last
    # row is squarely the latter and still answers 200, because substituting an unknown profile
    # lands on the default the pod already runs on. Every row here asserts NO restart reason,
    # so the operator gets no sync-visible signal at all in this class: no 409, no warning (these
    # envs' last bring-up carried none) and, per CT-16, nothing recorded on the issue list.
    on_disk = copy.deepcopy(SAMPLE_MANIFEST)
    on_disk[key] = value
    running = copy.deepcopy(SAMPLE_MANIFEST)
    if running_edit:
        del running[running_edit]  # running on the default, having never named one

    context, _ = _make_running(
        config, settings, metadata_store, on_disk=on_disk, running_manifest=running
    )

    result = context.sync_service.sync(ENV_ID, SyncMode.safe_sync)

    assert result.restart_reason is None  # no 409 was raised, and nothing to restart for
    assert result.restart_performed is False
    meta = metadata_store.read(ENV_ID)
    assert meta is not None and meta.issues == []


# --- slice 099: the two fatal catalog conditions at the sync seam --------------------------


def test_sync_unreadable_catalog_carries_the_shared_title_and_type(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # CT-32 + CT-33. The title is asserted against the CONSTANT, not a string literal, because the
    # requirement is that the create path and the sync path use ONE wording — two literals would
    # drift apart and both tests would still pass.
    context, core = _make_running(config, settings, metadata_store, on_disk=SAMPLE_MANIFEST)
    core.secrets.pop(CATALOG_SECRET_NAME)

    with pytest.raises(ProblemException) as exc:
        context.sync_service.sync(ENV_ID, SyncMode.safe_sync)

    problem = exc.value.problem
    assert problem.status == 503
    assert problem.type == "secret-catalog-unavailable"
    assert problem.title == CATALOG_UNAVAILABLE_TITLE
    assert problem.detail is not None
    assert "config.yaml" not in problem.title and "config.yaml" not in problem.detail


def test_sync_genuine_manifest_problem_is_still_422(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # CT-34: the new 503 branch sits BESIDE the ManifestInvalid mapping, it does not replace it. A
    # readable catalog plus a real manifest fault still answers 422 validation-error with its
    # existing title — the regression net for "the 503 swallowed the 422".
    #
    # The fault is an unrealizable homeOverlays entry. It used to be an unknown `profile`, which
    # slice 099 turned into a degrade; this one is a genuine manifest fault under any of the slice's
    # rulings, so it does not have to be re-chosen again as the remaining refusals move.
    on_disk = copy.deepcopy(SAMPLE_MANIFEST)
    on_disk["homeOverlays"] = ["..."]
    context, _ = _make_running(
        config, settings, metadata_store, on_disk=on_disk, running_manifest=SAMPLE_MANIFEST
    )

    with pytest.raises(ProblemException) as exc:
        context.sync_service.sync(ENV_ID, SyncMode.safe_sync)

    problem = exc.value.problem
    assert problem.status == 422
    assert problem.type == "validation-error"
    assert problem.title == ".kubecoder/config.yaml is invalid"


# --- slice 128: a manifest deleted out from under a running env ---------------------------


def test_sync_deleted_manifest_is_a_typed_422_and_mutates_nothing(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # R2: the file is GONE (not invalid) — ManifestNotFound used to escape unmapped and leave the
    # app as a bare 500. It maps to the same 422 validation-error as the invalid arm, with its own
    # title, and sync still refuses: no clone, no pod delete.
    # The primary checkout is absent as far as the stub is concerned, so _sync_repos WOULD record
    # a clone for it — that is what makes the empty-syncs leg below pin "the read precedes every
    # clone" rather than hold vacuously.
    git = RecordingGit(absent={"DesignAssistant"})
    context, core = _make_running(
        config, settings, metadata_store, on_disk=SAMPLE_MANIFEST, git=git
    )
    manifest_file = (
        metadata_store.env_dir(ENV_ID) / "work" / "DesignAssistant" / ".kubecoder" / "config.yaml"
    )
    manifest_file.unlink()

    with pytest.raises(ProblemException) as exc:
        context.sync_service.sync(ENV_ID, SyncMode.full_sync)

    problem = exc.value.problem
    assert problem.status == 422
    assert problem.type == "validation-error"
    assert problem.title == ".kubecoder/config.yaml is missing"
    assert problem.detail is not None and ".kubecoder/config.yaml" in problem.detail
    # ManifestNotFound's own message is the controller's absolute on-disk path — a log detail, not
    # something to hand an operator reading this from inside their pod.
    assert str(metadata_store.env_dir(ENV_ID)) not in f"{problem.title}{problem.detail}"
    assert git.syncs == []  # the read refused ahead of every clone
    assert ("pod", ENV_ID) not in core.deleted  # a full-sync that refused restarts nothing


# --- HTTPS edge-offload front-Service convergence on non-restarting sync (slice 026; TS-06)


def _front_services_for(manifest: dict[str, Any]) -> list[dict[str, Any]]:
    """The front Services PodComposer would compose for ``manifest`` (the running side)."""
    config = ControllerConfig.model_validate(SAMPLE_CONFIG)
    composer = PodComposer(config, "kubecoder-prd", fake_secret_catalog(), SAMPLE_DEPLOYMENT_ID)
    composed = composer.compose(
        ENV_ID,
        REPO,
        Manifest.model_validate(manifest),
        "tok",
        f"{ENV_ID}.self-tok",
        None,
        catalog_names=composer.catalog_names(),
    )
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

    assert result.restart_reason is None  # offload is never a fingerprint member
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
    assert "the exposed ports" in exc.value.problem.restartReason
    assert git.syncs == []  # nothing pulled
    assert front not in core.services_named  # no front Service created
    assert ("pod", ENV_ID) not in core.deleted


# --- slice 058: shared-repo sync routing + restart delta (TS-07-05, CT-09/CT-01, D122) --

_SHARED = {"url": "https://github.com/netide/Thing.git", "path": "libs/thing", "shared": True}


def test_safe_sync_add_shared_repo_is_409_restart_required(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # TS-07-05 (CT-09): on-disk ADDS a shared repo the running pod lacks → safe-sync 409
    # restart-required carrying shared-repos; nothing cloned, no pod delete.
    on_disk = copy.deepcopy(SAMPLE_MANIFEST)
    on_disk["repos"] = [_SHARED]
    git = RecordingGit()
    context, core = _make_running(
        config, settings, metadata_store, on_disk=on_disk, running_manifest=SAMPLE_MANIFEST, git=git
    )

    with pytest.raises(ProblemException) as exc:
        context.sync_service.sync(ENV_ID, SyncMode.safe_sync)

    assert exc.value.problem.status == 409
    assert exc.value.problem.type == "restart-required"
    assert "the shared repositories" in exc.value.problem.restartReason
    assert git.syncs == []  # detect-before-pull: nothing cloned
    assert ("pod", ENV_ID) not in core.deleted


def test_full_sync_shared_repo_recreates(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # TS-07-05 (CT-09): full-sync with a shared-repo delta initiates a stop→start recreate.
    on_disk = copy.deepcopy(SAMPLE_MANIFEST)
    on_disk["repos"] = [_SHARED]
    git = RecordingGit()
    context, core = _make_running(
        config, settings, metadata_store, on_disk=on_disk, running_manifest=SAMPLE_MANIFEST, git=git
    )

    result = context.sync_service.sync(ENV_ID, SyncMode.full_sync)

    assert result.mode == SyncMode.full_sync
    assert result.restart_performed is True
    assert "the shared repositories" in result.restart_reason
    assert ("pod", ENV_ID) in core.deleted  # stop deleted the pod


def test_sync_clones_absent_shared_repo_into_pool(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # TS-07-01 (sync side): a shared repo present in both running + on-disk (no delta) but whose
    # clone is absent → cloned into <slug>/repos/<repo-slug> and chowned to the env uid, reported
    # keyed by its /work MOUNT path (D7).
    both = copy.deepcopy(SAMPLE_MANIFEST)
    both["repos"] = [_SHARED]
    git = RecordingGit(absent={"netide-thing"})  # the shared clone dir is missing → cloned
    context, core = _make_running(
        config, settings, metadata_store, on_disk=both, running_manifest=both, git=git
    )
    storage = context.sync_service._storage
    shared_dest = str(storage.shared_repo_dir(ENV_ID, "netide-thing"))
    chowned: list[str] = []
    storage.chown_shared_repo = lambda _env_id, slug: chowned.append(slug)  # type: ignore[method-assign]

    result = context.sync_service.sync(ENV_ID, SyncMode.safe_sync)

    assert result.restart_reason is None  # same shared set on both sides → no restart
    assert shared_dest in [d for _u, d, _r in git.syncs]  # cloned into the pool
    assert chowned == ["netide-thing"]  # the fresh shared clone was handed to the env uid
    # reported keyed by the /work mount path, not the repo-slug
    assert [r.path for r in result.repos if r.outcome == RepoSyncOutcome.cloned] == ["libs/thing"]


# --- slice 083: a stale deployment stamp is NOT a restart-needed delta (D156) -----------


def test_safe_sync_over_a_pod_from_the_previous_deployment_does_not_409(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # TS-09-06 (CT-06): between a deploy and the boot roll, every running env's pod carries the
    # PREVIOUS deployment id while the context's composer stamps the current one. Driven through the
    # sync service (so the 409 gate is really exercised): safe-sync must return cleanly — no
    # restart-required, no pod delete. Were the stamp a fingerprint member, EVERY safe-sync after a
    # deploy would 409.
    context, core = _make_running(
        config,
        settings,
        metadata_store,
        on_disk=SAMPLE_MANIFEST,
        running_deployment_id="2026-07-01 00:00:00Z",
    )
    running = core.pods_named[ENV_ID]["metadata"]["annotations"]
    assert running[DEPLOYMENT_ID_ANNOTATION] == "2026-07-01 00:00:00Z"
    assert settings.deployment_id == SAMPLE_DEPLOYMENT_ID  # the composer stamps a different id

    result = context.sync_service.sync(ENV_ID, SyncMode.safe_sync)

    assert result.restart_reason is None
    assert result.restart_performed is False
    assert ("pod", ENV_ID) not in core.deleted


# --- slice 102: an `env` delta reaches the mode gate (R5, D167) -------------------------
#
# Driven through the sync service (the route body), not `compute_restart_reason` — the point is
# that the new member needs no gate logic of its own: it rides the three existing modes for free.
# Both sides compose from the same config here, so these exercise the MANIFEST half of the merge;
# the profile half is covered in test_restart_fingerprint.py.


def _env_manifests() -> tuple[dict[str, Any], dict[str, Any]]:
    """A (running, on-disk) manifest pair differing only in one `env` value."""
    running = copy.deepcopy(SAMPLE_MANIFEST)
    running["env"] = [{"name": "APP_MODE", "value": "dev"}]
    on_disk = copy.deepcopy(running)
    on_disk["env"] = [{"name": "APP_MODE", "value": "prod"}]
    return running, on_disk


def test_safe_sync_env_edit_is_409_restart_required(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # R5: env vars are baked into the pod spec, so a running pod cannot absorb an `env` edit in
    # place — safe-sync 409s restart-required naming `env`, with zero mutation.
    running_manifest, on_disk = _env_manifests()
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
    assert exc.value.problem.restartReason == "the environment variables changed"
    assert git.syncs == []  # detect-before-pull: nothing cloned
    assert ("pod", ENV_ID) not in core.deleted


def test_partial_sync_reports_env_delta_unapplied(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # Partial-sync reports the `env` delta detected-but-unapplied and never restarts.
    running_manifest, on_disk = _env_manifests()
    context, core = _make_running(
        config,
        settings,
        metadata_store,
        on_disk=on_disk,
        running_manifest=running_manifest,
    )

    result = context.sync_service.sync(ENV_ID, SyncMode.partial_sync)

    assert result.restart_reason == "the environment variables changed"
    assert result.restart_performed is False
    assert ("pod", ENV_ID) not in core.deleted


def test_full_sync_env_edit_recreates(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # Full-sync takes the existing stop→start path, so the recreated pod carries the new value.
    running_manifest, on_disk = _env_manifests()
    context, core = _make_running(
        config,
        settings,
        metadata_store,
        on_disk=on_disk,
        running_manifest=running_manifest,
    )

    result = context.sync_service.sync(ENV_ID, SyncMode.full_sync)

    assert result.restart_performed is True
    assert result.restart_reason == "the environment variables changed"
    assert ("pod", ENV_ID) in core.deleted  # stop deleted the pod
    recreated = core.pods_named[ENV_ID]["spec"]["containers"][0]["env"]
    assert {"name": "APP_MODE", "value": "prod"} in recreated  # start composed the new value


def test_safe_sync_unchanged_env_does_not_409(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # The steady state at the gate: an env whose `env` block is the same on both sides syncs
    # cleanly. Pairs with the fingerprint-level steady-state test — the member must not put a
    # running environment into a permanent restart-required loop.
    both = copy.deepcopy(SAMPLE_MANIFEST)
    both["env"] = [{"name": "APP_MODE", "value": "dev"}]
    context, core = _make_running(
        config, settings, metadata_store, on_disk=both, running_manifest=both
    )

    result = context.sync_service.sync(ENV_ID, SyncMode.safe_sync)

    assert result.restart_reason is None
    assert result.restart_performed is False
    assert ("pod", ENV_ID) not in core.deleted


# --- slice 064: home overlays + kube write grants reach the mode gate (R5/R6) -----------
#
# Driven through the sync service (the route body), like the `env` member above: neither new
# member needs gate logic of its own — both ride the three existing modes — and the full-sync
# recreate is what actually applies the mount the running pod lacks.


def test_safe_sync_home_overlay_edit_is_409_restart_required(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # R5 (#85): on-disk adds a `homeOverlays` entry the running pod does not mount → safe-sync
    # 409 restart-required, zero mutation.
    on_disk = copy.deepcopy(SAMPLE_MANIFEST)
    on_disk["homeOverlays"] = [".m2"]
    git = RecordingGit()
    context, core = _make_running(
        config, settings, metadata_store, on_disk=on_disk, running_manifest=SAMPLE_MANIFEST, git=git
    )

    with pytest.raises(ProblemException) as exc:
        context.sync_service.sync(ENV_ID, SyncMode.safe_sync)

    assert exc.value.problem.status == 409
    assert exc.value.problem.type == "restart-required"
    assert exc.value.problem.restartReason == "the home overlays changed"
    assert git.syncs == []  # detect-before-pull: nothing cloned
    assert ("pod", ENV_ID) not in core.deleted


def test_full_sync_home_overlay_edit_recreates_with_the_overlay_mounted(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # ... and the full-sync stop→start is what applies it: the recreated pod carries the overlay's
    # hostPath volume AND the dev-container mount over the shared home.
    on_disk = copy.deepcopy(SAMPLE_MANIFEST)
    on_disk["homeOverlays"] = [".m2"]
    context, core = _make_running(
        config, settings, metadata_store, on_disk=on_disk, running_manifest=SAMPLE_MANIFEST
    )

    result = context.sync_service.sync(ENV_ID, SyncMode.full_sync)

    assert result.restart_performed is True
    assert result.restart_reason == "the home overlays changed"
    assert ("pod", ENV_ID) in core.deleted  # stop deleted the pod
    recreated = core.pods_named[ENV_ID]
    assert any(v["name"] == "home-m2" for v in recreated["spec"]["volumes"])
    assert any(
        m["name"] == "home-m2" and m["mountPath"].endswith("/.m2")
        for m in recreated["spec"]["containers"][0]["volumeMounts"]
    )


def test_safe_sync_kube_write_grant_toggle_is_409_restart_required(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # R6 (#200): flipping `kubeDevWrite` in the project's .kubecoder/config.yaml → safe-sync 409
    # restart-required. Before this slice the delta was empty, so the grant silently did not take
    # effect until something else forced a full-sync.
    on_disk = copy.deepcopy(SAMPLE_MANIFEST)
    on_disk["capabilities"] = {"github": "rw", "kubeDevWrite": True}
    git = RecordingGit()
    context, core = _make_running(
        config, settings, metadata_store, on_disk=on_disk, running_manifest=SAMPLE_MANIFEST, git=git
    )

    with pytest.raises(ProblemException) as exc:
        context.sync_service.sync(ENV_ID, SyncMode.safe_sync)

    assert exc.value.problem.status == 409
    assert exc.value.problem.type == "restart-required"
    assert exc.value.problem.restartReason == "the Kubernetes access changed"
    assert git.syncs == []
    assert ("pod", ENV_ID) not in core.deleted


def test_full_sync_kube_write_grant_recreates_with_both_carriers(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # ... and the recreate applies BOTH carriers of the grant: the write-kubeconfig projection the
    # member reads, and the worker present-flag in the env.json ConfigMap — which is why that flag
    # needs no member of its own (D085: one `_effective_grants` resolution feeds both).
    on_disk = copy.deepcopy(SAMPLE_MANIFEST)
    on_disk["capabilities"] = {"github": "rw", "kubeDevWrite": True}
    context, core = _make_running(
        config, settings, metadata_store, on_disk=on_disk, running_manifest=SAMPLE_MANIFEST
    )

    result = context.sync_service.sync(ENV_ID, SyncMode.full_sync)

    assert result.restart_performed is True
    assert result.restart_reason == "the Kubernetes access changed"
    assert ("pod", ENV_ID) in core.deleted
    recreated = core.pods_named[ENV_ID]
    assert any(v["name"] == "kubeconfig-dev-write" for v in recreated["spec"]["volumes"])
    assert any(
        m["name"] == "kubeconfig-dev-write"
        for m in recreated["spec"]["containers"][0]["volumeMounts"]
    )
    env_json = core.config_maps[naming.env_config_map_name(ENV_ID)]["data"]["env.json"]
    assert '"kubeDevWrite":true' in env_json


def test_safe_sync_unchanged_mount_members_do_not_409(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # The steady state at the gate for both members at once: an env whose overlays and grants are
    # the same on both sides syncs cleanly — the pair to the fingerprint-level steady-state test.
    both = copy.deepcopy(SAMPLE_MANIFEST)
    both["homeOverlays"] = [".m2"]
    both["capabilities"] = {"github": "rw", "kubeDevWrite": True}
    context, core = _make_running(
        config, settings, metadata_store, on_disk=both, running_manifest=both
    )

    result = context.sync_service.sync(ENV_ID, SyncMode.safe_sync)

    assert result.restart_reason is None
    assert result.restart_performed is False
    assert ("pod", ENV_ID) not in core.deleted


# --- the way out of recovery mode (slice 151) -------------------------------------------
# THE JOURNEY THE SLICE PROMISES, against TODAY's verbs: a dev connected to a recovery env fixes
# `.kubecoder/config.yaml` and re-enters normal mode WITHOUT leaving the environment. `full-sync`
# is the only verb the in-pod self-action principal holds that produces a new pod (auth.py), and it
# restarts unconditionally — so this pins that it works against a FLOOR pod, which is not a shape
# any other sync test drives.

_RECOVERY_REFUSAL = "manifest failed validation: tools[0].name: 'dev' is reserved"


def _make_recovery(
    config: ControllerConfig,
    settings: Settings,
    metadata_store: MetadataStore,
    *,
    on_disk: dict[str, Any],
):
    """A RUNNING env whose live pod is the recovery floor and whose record declares `recovery`,
    with ``on_disk`` as the file the dev has just edited."""
    write_env(metadata_store, ENV_ID, REPO, manifest=on_disk)
    metadata_store.set_mode(ENV_ID, EnvMode.recovery, _RECOVERY_REFUSAL)
    composer = PodComposer(
        ControllerConfig.model_validate(SAMPLE_CONFIG),
        "kubecoder-prd",
        fake_secret_catalog(),
        SAMPLE_DEPLOYMENT_ID,
    )
    floor = composer.compose_recovery(ENV_ID, REPO, "tok", f"{ENV_ID}.self-tok", None)
    core = FakeCoreV1()
    core.pods_named[ENV_ID] = floor.pod
    context = make_context(
        config, settings, metadata_store, core_v1=core, git=RecordingGit()
    )
    context.cache.set_pod(ENV_ID, LivePod(phase="Running", ready=True, node_name="srvk8s4"))
    return context, core


def test_a_fixed_file_full_syncs_a_recovery_env_back_to_normal(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # The dev fixes the file and hits Sync & Restart from inside the environment. The floor pod is
    # replaced by one composed from their own manifest, and the env leaves recovery — the only
    # exit there is. The fingerprint tolerates the floor pod (it matches no manifest at all), which
    # is what lets the restart be decided rather than crash.
    context, core = _make_recovery(config, settings, metadata_store, on_disk=SAMPLE_MANIFEST)

    result = context.sync_service.sync(ENV_ID, SyncMode.full_sync)

    assert result.restart_performed is True
    assert ("pod", ENV_ID) in core.deleted  # the floor pod went…
    assert ENV_ID in core.pods_named  # …and the manifest's pod came up in its place
    assert metadata_store.read(ENV_ID).mode is EnvMode.normal
    assert metadata_store.read(ENV_ID).recovery_refusal is None
    env = context.store.get(ENV_ID)
    assert env.mode is EnvMode.normal
    assert [p.port for p in env.ports] == [5000]  # what they declared is in effect


def test_a_still_broken_file_is_refused_with_the_floor_pod_left_running(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # The other side of the same journey: a second bad edit is refused BEFORE anything is torn
    # down, so the environment the dev is working inside stays up and they get the refusal where
    # they are — the 422's detail is what the IDE renders. "Never leaves you without a pod" is the
    # invariant, and a re-refusal is exactly where it would otherwise break.
    context, core = _make_recovery(config, settings, metadata_store, on_disk={"bogus": 1})

    with pytest.raises(ProblemException) as exc:
        context.sync_service.sync(ENV_ID, SyncMode.full_sync)

    assert exc.value.problem.status == 422
    assert "config.yaml" in exc.value.problem.title
    assert "bogus" in exc.value.problem.detail  # the refusal itself, not a stand-in
    assert ("pod", ENV_ID) not in core.deleted  # the floor pod is untouched…
    assert ENV_ID in core.pods_named
    assert metadata_store.read(ENV_ID).mode is EnvMode.recovery  # …and the env is still declared
