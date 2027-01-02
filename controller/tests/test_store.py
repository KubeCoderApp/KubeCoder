from __future__ import annotations

import json
import logging
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from kubecoder_contracts import (
    DeclaredRepo,
    EditorCapability,
    EditorCapabilityState,
    Endpoints,
    Environment,
    EnvIssue,
    EnvMode,
    EnvStatus,
    GithubLevel,
    HeldCertificate,
    IssueSeverity,
    PortType,
    SessionMode,
    SessionRegistryStatus,
    SessionState,
    SetupStatus,
    SetupStepStatus,
    SshdState,
    TunnelState,
)
from kubecoder_controller import live as live_module
from kubecoder_controller import naming
from kubecoder_controller import status as status_module
from kubecoder_controller import store as store_module
from kubecoder_controller.config import ControllerConfig, FleetAdapter, Settings
from kubecoder_controller.constants import CATALOG_IMAGES_ANNOTATION
from kubecoder_controller.live import (
    ContainerTermination,
    LiveCache,
    LivePod,
    LiveService,
    WorkerStatusCache,
    live_pod_from_obj,
)
from kubecoder_controller.metadata import (
    QUARANTINE_FILENAME,
    UNKNOWN_REPO,
    EnvOp,
    MetadataStore,
    ReadyWatermark,
)
from kubecoder_controller.own_address import OwnAddress
from kubecoder_controller.store import EnvironmentStore

from .conftest import (
    IMAGE_BUILDER_CONFIG_BLOCK,
    SAMBA_CONFIG_BLOCK,
    SAMPLE_CONFIG,
    SAMPLE_DEPLOYMENT_ID,
    SAMPLE_MANIFEST,
    SSHD_CONFIG_BLOCK,
    make_store,
    seed_worker_status,
    session_entry,
    session_view,
    write_corrupt_env,
    write_env,
    write_session_registry,
)


def _store(
    config, settings, metadata_store, own_address: OwnAddress | None = None
) -> tuple[EnvironmentStore, LiveCache, WorkerStatusCache]:
    cache = LiveCache()
    worker_status_cache = WorkerStatusCache()
    store = make_store(config, settings, metadata_store, cache, worker_status_cache, own_address)
    return store, cache, worker_status_cache


def test_reconstructs_running_environment(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    env_id = "pvginkel-designassistant-abc123"
    write_env(
        metadata_store,
        env_id,
        "pvginkel/DesignAssistant",
        manifest=SAMPLE_MANIFEST,
    )
    store, cache, wsc = _store(config, settings, metadata_store)
    seed_worker_status(
        wsc,
        env_id,
        tunnel_state="active",
        tunnel_url="vscode://vscode-remote/tunnel+abc/work",
    )
    cache.set_pod(
        env_id,
        LivePod(
            phase="Running",
            ready=True,
            node_name="srvk8s4",
            restart_count=0,
            # The sidecars this pod runs: `services` lists a service only when the pod's own
            # container names hold the one composition builds for it (slice 142).
            container_names=frozenset({"postgres", "minio"}),
        ),
    )
    cache.set_service(env_id, LiveService(load_balancer_ip="192.0.2.37", ipv4="192.0.2.37"))

    env = store.get(env_id)
    assert env is not None
    assert env.status == EnvStatus.running
    assert env.repo == "pvginkel/DesignAssistant"
    assert env.ref == "develop"
    assert env.profile == "claude-dev"
    assert env.memory_limit == "8Gi"
    # RE-04: the env_folder read-model value nests under <slug>/envs/<hash> (D122); wire shape same.
    assert env.storage.env_folder == "/zpool-dev/pvginkel-designassistant/envs/abc123"

    assert env.pod is not None and env.pod.ready and env.pod.node_name == "srvk8s4"

    assert env.capabilities.code_tunnel.auto_start is False
    assert env.capabilities.code_tunnel.state == "active"
    # slice 027: the surfaced url is the https redirect link, NOT the raw worker vscode:// value.
    assert (
        env.capabilities.code_tunnel.url
        == f"https://kubecoder.home/environments/{env_id}/tunnel/open"
    )
    assert env.capabilities.github.level == GithubLevel.rw

    services = {s.name: s for s in env.services}
    assert services["postgres"].exposed_ports == []
    assert services["minio"].state == "ready"
    assert services["minio"].exposed_ports[0].url == f"http://{env_id}.home:9000"

    assert env.ports[0].name == "web"
    assert env.ports[0].url == f"http://{env_id}.home:5000"

    assert env.endpoints.host == f"{env_id}.home"
    assert env.endpoints.dns_name == f"{env_id}.home"
    assert env.endpoints.load_balancer_ip == "192.0.2.37"

    assert env.setup is None  # the seeded cache entry carried no setup blob


def test_samba_capability_projects_from_config_block_presence(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # CT-02: the samba capability mirrors the presence of the ``controllerConfig.samba`` block —
    # the deployment-wide on/off switch (D139) — and nothing else. The SAME env projected under a
    # config WITH the block reports enabled, and under the shared samba-less SAMPLE_CONFIG reports
    # disabled, even though it is running and projects a dns name (the dead-SMB-line case).
    env_id = "e-samba"
    write_env(metadata_store, env_id, "pvginkel/DA", manifest=SAMPLE_MANIFEST)

    samba_config = ControllerConfig.model_validate({**SAMPLE_CONFIG, "samba": SAMBA_CONFIG_BLOCK})
    with_samba, cache, _wsc = _store(samba_config, settings, metadata_store)
    cache.set_pod(env_id, LivePod(phase="Running", ready=True, node_name="srvk8s4"))

    enabled = with_samba.get(env_id)
    assert enabled is not None
    assert enabled.status == EnvStatus.running
    assert enabled.endpoints.dns_name == f"{env_id}.home"
    assert enabled.capabilities.samba.enabled is True

    # SAMPLE_CONFIG deliberately carries no samba block (see its conftest note).
    without_samba, cache2, _wsc2 = _store(config, settings, metadata_store)
    cache2.set_pod(env_id, LivePod(phase="Running", ready=True, node_name="srvk8s4"))

    disabled = without_samba.get(env_id)
    assert disabled is not None
    assert disabled.status == EnvStatus.running
    assert disabled.endpoints.dns_name == f"{env_id}.home"
    assert disabled.capabilities.samba.enabled is False


def test_sshd_capability_projects_from_the_config_switch(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # The sshd capability is deployment-wide like samba's, but the switch is the block's own
    # `enabled`, not its presence — `config.sshd` is never None. The SAME env projected under a
    # config with the enabled block reports enabled; under the shared SAMPLE_CONFIG, which carries
    # no sshd block at all and so resolves to the resting default, it reports disabled. `state`
    # rests at `disabled` and `url` at None on both: those are worker-derived and land later.
    env_id = "e-sshd"
    write_env(metadata_store, env_id, "pvginkel/DA", manifest=SAMPLE_MANIFEST)

    sshd_config = ControllerConfig.model_validate({**SAMPLE_CONFIG, "sshd": SSHD_CONFIG_BLOCK})
    with_sshd, cache, _wsc = _store(sshd_config, settings, metadata_store)
    cache.set_pod(env_id, LivePod(phase="Running", ready=True, node_name="srvk8s4"))

    enabled = with_sshd.get(env_id)
    assert enabled is not None
    assert enabled.capabilities.sshd.enabled is True
    assert enabled.capabilities.sshd.state is SshdState.disabled
    assert enabled.capabilities.sshd.url is None

    without_sshd, cache2, _wsc2 = _store(config, settings, metadata_store)
    cache2.set_pod(env_id, LivePod(phase="Running", ready=True, node_name="srvk8s4"))

    disabled = without_sshd.get(env_id)
    assert disabled is not None
    assert disabled.capabilities.sshd.enabled is False

    # The flag is deployment-wide, so it rides the wire under the bare `sshd` key on every env.
    assert disabled.model_dump(by_alias=True)["capabilities"]["sshd"] == {
        "enabled": False,
        "state": "disabled",
        "url": None,
    }


def _sshd_env(
    settings: Settings,
    metadata_store: MetadataStore,
    *,
    pod_age: timedelta = timedelta(minutes=30),
    enabled: bool = True,
    step_ca: bool = True,
    **worker: Any,
) -> Any:
    """An env under an sshd-enabled deployment, projected with the worker sshd state ``worker``
    describes and a pod that started ``pod_age`` ago (the anchor the transport warnings' grace is
    measured from). ``enabled``/``step_ca`` flip the two deployment-side halves."""
    env_id = "e-sshd-warn"
    write_env(metadata_store, env_id, "pvginkel/DA", manifest=SAMPLE_MANIFEST)
    block = {**SSHD_CONFIG_BLOCK, "enabled": enabled}
    if not step_ca:
        block = {k: v for k, v in block.items() if k != "stepCa"}
    config = ControllerConfig.model_validate({**SAMPLE_CONFIG, "sshd": block})
    store, cache, wsc = _store(config, settings, metadata_store)
    cache.set_pod(
        env_id,
        LivePod(
            phase="Running",
            ready=True,
            node_name="srvk8s4",
            started_at=datetime.now(UTC) - pod_age,
        ),
    )
    if worker:
        seed_worker_status(wsc, env_id, **worker)
    env = store.get(env_id)
    assert env is not None
    return env


def _sshd_warnings(env: Any) -> list[str]:
    # The transport's entries are the only ones on the channel that name SSH.
    return [i.title for i in env.issues if "SSH" in i.title]


def test_sshd_capability_projects_the_worker_state_and_this_controllers_redirect(
    settings: Settings, metadata_store: MetadataStore
) -> None:
    # The worker-derived half: `state` passes the worker's value through, and `url` is the
    # controller's own https ssh/open link — present iff the worker reports `running`, and NEVER
    # the raw vscode:// deep link the route redirects to (D089, no-loop).
    running = _sshd_env(
        settings,
        metadata_store,
        sshd_state="running",
        sshd_opens="/work/DA",
        sshd_certificate_not_after=datetime.now(UTC) + timedelta(hours=168),
    )
    assert running.capabilities.sshd.state is SshdState.running
    assert (
        running.capabilities.sshd.url == "https://kubecoder.home/environments/e-sshd-warn/ssh/open"
    )

    failed = _sshd_env(settings, metadata_store, sshd_state="failed")
    assert failed.capabilities.sshd.state is SshdState.failed
    assert failed.capabilities.sshd.url is None


def test_sshd_state_rests_at_disabled_without_a_worker_status_entry(
    settings: Settings, metadata_store: MetadataStore
) -> None:
    # The cache-presence gate the tunnel already uses: a stopped or unreachable env holds no entry,
    # so its transport reads `disabled` with no url — while `enabled` keeps reporting the
    # deployment-wide switch, which no pod state can change.
    env = _sshd_env(settings, metadata_store)
    assert env.capabilities.sshd.enabled is True
    assert env.capabilities.sshd.state is SshdState.disabled
    assert env.capabilities.sshd.url is None
    assert _sshd_warnings(env) == []


@pytest.mark.parametrize("state", ["failed", "starting"])
def test_a_down_sshd_is_one_warning_across_the_restart_backoff(
    settings: Settings, metadata_store: MetadataStore, state: str
) -> None:
    # The supervisor alternates `failed` (for the whole backoff) and `starting` while sshd keeps
    # crashing, so both states derive the SAME entry: the warning holds steady across the loop
    # instead of appearing and clearing on every pass of it.
    env = _sshd_env(settings, metadata_store, sshd_state=state)
    assert _sshd_warnings(env) == [store_module._SSHD_DOWN_TITLE]
    issue = env.issues[-1]
    assert issue.severity is IssueSeverity.warning
    assert issue.time is None  # live, re-derived — never stored (CT-20)
    assert env.status is EnvStatus.running  # no sshd condition touches readiness or lifecycle


@pytest.mark.parametrize("state", ["failed", "starting", "awaiting-identity"])
def test_the_transport_warnings_stay_quiet_through_the_bring_up_grace(
    settings: Settings, metadata_store: MetadataStore, state: str
) -> None:
    # Every healthy env passes through `awaiting-identity` and `starting` on its way up, so a pod
    # that has only just started carries no entry; the same state on a pod that has been up for
    # half an hour does.
    fresh = _sshd_env(settings, metadata_store, pod_age=timedelta(seconds=5), sshd_state=state)
    assert _sshd_warnings(fresh) == []
    assert _sshd_warnings(_sshd_env(settings, metadata_store, sshd_state=state)) != []


def test_an_sshd_stuck_without_an_identity_names_the_missing_host_key(
    settings: Settings, metadata_store: MetadataStore
) -> None:
    # A transport waiting past the grace for the controller's first push is a distinct fault from a
    # crashing one — the fix is the controller's, not the environment's — so it carries its own
    # entry rather than the down one.
    env = _sshd_env(settings, metadata_store, sshd_state="awaiting-identity")
    assert _sshd_warnings(env) == [store_module._SSHD_NO_IDENTITY_TITLE]


def test_a_running_sshd_without_a_certificate_warns_only_where_one_was_asked_for(
    settings: Settings, metadata_store: MetadataStore
) -> None:
    # A bare host key is a RUNNING transport, not a failure (the CA outage the spec's §4.2 step 4
    # requires never to block sshd): the entry says the key is uncertified, and it fires only under
    # a deployment that configured `stepCa` — a deployment that asked for no certificate is not
    # missing one.
    bare = _sshd_env(settings, metadata_store, sshd_state="running", sshd_opens="/work/DA")
    assert _sshd_warnings(bare) == [store_module._SSHD_NO_CERT_TITLE]

    certified = _sshd_env(
        settings,
        metadata_store,
        sshd_state="running",
        sshd_opens="/work/DA",
        sshd_certificate_not_after=datetime.now(UTC) + timedelta(hours=168),
    )
    assert _sshd_warnings(certified) == []

    no_ca = _sshd_env(
        settings, metadata_store, step_ca=False, sshd_state="running", sshd_opens="/work/DA"
    )
    assert _sshd_warnings(no_ca) == []


@pytest.mark.parametrize("remaining", [timedelta(hours=23), timedelta(hours=-1)])
def test_a_host_certificate_running_out_carries_its_own_warning(
    settings: Settings, metadata_store: MetadataStore, remaining: timedelta
) -> None:
    # The presence check alone read an EXPIRED certificate as certified, so the operator got no
    # signal for the one shape of this fault that costs them their `@cert-authority` clients. Under
    # 24h left — already past expiry included — is its own entry rather than a reword of the
    # uncertified one, whose "Connections still work" is exactly what stops being true here.
    env = _sshd_env(
        settings,
        metadata_store,
        sshd_state="running",
        sshd_opens="/work/DA",
        sshd_certificate_not_after=datetime.now(UTC) + remaining,
    )
    assert _sshd_warnings(env) == [store_module._SSHD_STALE_CERT_TITLE]
    issue = next(i for i in env.issues if i.title == store_module._SSHD_STALE_CERT_TITLE)
    assert issue.severity is IssueSeverity.warning  # D165: the env still starts and still runs
    assert issue.detail != store_module._SSHD_NO_CERT_DETAIL
    assert issue.time is None  # live, re-derived — never stored (CT-20)
    # The Open control stays: it is the way in for a client that carries no `@cert-authority` line.
    assert env.capabilities.sshd.url is not None


def test_a_certificate_with_more_than_a_day_left_is_quiet(
    settings: Settings, metadata_store: MetadataStore
) -> None:
    # Renewal fires at 48h remaining, so a healthy env never trips the stale entry, and neither
    # does one just above the threshold whose renewal has yet to run down its lead time.
    for remaining in (timedelta(hours=25), timedelta(hours=47)):
        env = _sshd_env(
            settings,
            metadata_store,
            sshd_state="running",
            sshd_opens="/work/DA",
            sshd_certificate_not_after=datetime.now(UTC) + remaining,
        )
        assert _sshd_warnings(env) == []


def test_a_deployment_without_the_transport_carries_no_sshd_warning(
    settings: Settings, metadata_store: MetadataStore
) -> None:
    # Both quiet halves: a deployment with the switch off says nothing whatever the worker reports,
    # and an env pod composed BEFORE the switch was turned on (its worker reports `disabled`) is
    # not degraded — the next roll composes it.
    off = _sshd_env(settings, metadata_store, enabled=False, sshd_state="failed")
    assert _sshd_warnings(off) == []
    assert off.capabilities.sshd.enabled is False

    unrolled = _sshd_env(settings, metadata_store, sshd_state="disabled")
    assert _sshd_warnings(unrolled) == []


EDITOR_ENV = "e-editor"
EDITOR_OPENS = "/work/DA/DA.code-workspace"


def _editor_env(
    config: ControllerConfig,
    settings: Settings,
    metadata_store: MetadataStore,
    *,
    pod_age: timedelta | None = timedelta(minutes=30),
    pod_ip: str | None = "10.42.3.17",
    **worker: Any,
) -> Any:
    """An env projected with the worker's editor report ``worker`` describes (no worker status at
    all when it is empty) and a pod that started ``pod_age`` ago on ``pod_ip`` — or no pod, when
    ``pod_age`` is None."""
    write_env(metadata_store, EDITOR_ENV, "pvginkel/DA", manifest=SAMPLE_MANIFEST)
    store, cache, wsc = _store(config, settings, metadata_store)
    if pod_age is not None:
        cache.set_pod(
            EDITOR_ENV,
            LivePod(
                phase="Running",
                ready=True,
                node_name="srvk8s4",
                started_at=datetime.now(UTC) - pod_age,
                pod_ip=pod_ip,
            ),
        )
    if worker:
        seed_worker_status(wsc, EDITOR_ENV, **worker)
    env = store.get(EDITOR_ENV)
    assert env is not None
    return env


def _editor_warnings(env: Any) -> list[EnvIssue]:
    return [i for i in env.issues if i.title == store_module._EDITOR_DOWN_TITLE]


def test_a_running_editor_projects_its_address_base_path_and_folder(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # The address is the pod's IP and the gate's port as the worker reports it — the controller
    # holds no port of its own, so a different report moves it.
    env = _editor_env(
        config,
        settings,
        metadata_store,
        editor_state="running",
        editor_opens=EDITOR_OPENS,
        editor_port=44558,
    )
    assert env.capabilities.editor == EditorCapability(
        state=EditorCapabilityState.running,
        address="10.42.3.17:44558",
        base_path="/code/e-editor",
        opens=EDITOR_OPENS,
    )
    moved = _editor_env(
        config,
        settings,
        metadata_store,
        editor_state="running",
        editor_opens=EDITOR_OPENS,
        editor_port=45000,
    )
    assert moved.capabilities.editor.address == "10.42.3.17:45000"
    assert _editor_warnings(env) == []


@pytest.mark.parametrize("state", ["starting", "failed"])
def test_an_editor_not_running_projects_its_state_and_no_address(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore, state: str
) -> None:
    env = _editor_env(config, settings, metadata_store, editor_state=state)
    assert env.capabilities.editor == EditorCapability(
        state=EditorCapabilityState(state),
        address=None,
        base_path="/code/e-editor",
        opens=None,
    )


@pytest.mark.parametrize(
    ("pod_age", "pod_ip", "worker"),
    [
        # A stopped env: no pod and no worker status.
        (None, None, {}),
        # A running pod whose worker status the controller does not hold — one it cannot read, or a
        # worker from before the editor, whose status failed the parse and was cleared.
        (timedelta(minutes=30), "10.42.3.17", {}),
        # A status entry outliving its pod for a moment: no address to give, so no state either.
        (None, None, {"editor_state": "running", "editor_opens": EDITOR_OPENS, "editor_port": 1}),
    ],
)
def test_an_env_without_a_worker_status_and_a_pod_reads_none_with_its_base_path(
    config: ControllerConfig,
    settings: Settings,
    metadata_store: MetadataStore,
    pod_age: timedelta | None,
    pod_ip: str | None,
    worker: dict[str, Any],
) -> None:
    env = _editor_env(config, settings, metadata_store, pod_age=pod_age, pod_ip=pod_ip, **worker)
    assert env.capabilities.editor == EditorCapability(
        state=EditorCapabilityState.none,
        address=None,
        base_path="/code/e-editor",
        opens=None,
    )
    assert _editor_warnings(env) == []


def test_the_editor_base_path_is_the_env_id_whatever_the_display_name(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # A rename moves nothing: the path names the env by its id, never its display name.
    write_env(metadata_store, EDITOR_ENV, "pvginkel/DA", manifest=SAMPLE_MANIFEST)
    metadata_store.set_name(EDITOR_ENV, "My editor")
    store, _cache, _wsc = _store(config, settings, metadata_store)
    env = store.get(EDITOR_ENV)
    assert env is not None
    assert env.name == "My editor"
    assert env.capabilities.editor.base_path == "/code/e-editor"


@pytest.mark.parametrize("state", ["failed", "starting"])
def test_a_down_editor_is_one_warning_across_the_restart_backoff(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore, state: str
) -> None:
    # The supervisor alternates `failed` and `starting` while the editor keeps exiting, so both
    # derive the same entry, in the ruled words, and it touches neither readiness nor status.
    env = _editor_env(config, settings, metadata_store, editor_state=state)
    assert _editor_warnings(env) == [
        EnvIssue(
            severity=IssueSeverity.warning,
            title="The environment's web editor is down",
            detail=(
                "VS Code's server for the browser is not answering in this environment. "
                "Everything else about the environment is unaffected. Check the environment's "
                "logs, then restart the environment."
            ),
        )
    ]
    assert env.status is EnvStatus.running


@pytest.mark.parametrize("state", ["failed", "starting"])
def test_the_editor_warning_waits_two_minutes_from_the_pods_start(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore, state: str
) -> None:
    # The grace is anchored on the pod's start: an editor still coming up in a fresh pod is quiet,
    # and one that has not answered for past two minutes of the pod's life is reported.
    inside = timedelta(minutes=2) - timedelta(seconds=5)
    past = timedelta(minutes=2) + timedelta(seconds=5)
    fresh = _editor_env(config, settings, metadata_store, pod_age=inside, editor_state=state)
    assert _editor_warnings(fresh) == []
    late = _editor_env(config, settings, metadata_store, pod_age=past, editor_state=state)
    assert len(_editor_warnings(late)) == 1


def test_the_editor_warning_goes_once_the_editor_answers(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # Derived on every read from the worker's report: the read after the editor answers carries
    # no entry, with nothing stored to clear.
    write_env(metadata_store, EDITOR_ENV, "pvginkel/DA", manifest=SAMPLE_MANIFEST)
    store, cache, wsc = _store(config, settings, metadata_store)
    cache.set_pod(
        EDITOR_ENV,
        LivePod(
            phase="Running",
            ready=True,
            node_name="srvk8s4",
            started_at=datetime.now(UTC) - timedelta(minutes=30),
            pod_ip="10.42.3.17",
        ),
    )
    seed_worker_status(wsc, EDITOR_ENV, editor_state="failed")
    down = store.get(EDITOR_ENV)
    assert down is not None and len(_editor_warnings(down)) == 1
    seed_worker_status(
        wsc, EDITOR_ENV, editor_state="running", editor_opens=EDITOR_OPENS, editor_port=44558
    )
    up = store.get(EDITOR_ENV)
    assert up is not None and _editor_warnings(up) == []
    assert metadata_store.read(EDITOR_ENV).issues == []


def test_logs_url_projects_from_headlamp_template_presence(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # D171: the surfaced logs link is DERIVED (externalBaseUrl + our own route), not configured on
    # a consumer, and it is present iff `headlampLogsUrl` is — i.e. iff GET /logs/{envId} would
    # actually redirect. The SAME env projected under a config with the template carries the link;
    # under the shared template-less SAMPLE_CONFIG it is None, so the snapshot never advertises a
    # link that would 404. Modelled on the samba presence test above.
    env_id = "e-logs"
    write_env(metadata_store, env_id, "pvginkel/DA", manifest=SAMPLE_MANIFEST)

    logs_config = ControllerConfig.model_validate(
        {**SAMPLE_CONFIG, "headlampLogsUrl": "https://headlamp.home/c/main/pods/ns/{env_id}?logs"}
    )
    with_template, cache, _wsc = _store(logs_config, settings, metadata_store)
    cache.set_pod(env_id, LivePod(phase="Running", ready=True, node_name="srvk8s4"))

    configured = with_template.get(env_id)
    assert configured is not None
    assert configured.logs_url == f"https://kubecoder.home/logs/{env_id}"
    # The surfaced value is OUR route; the operator's Headlamp deep link stays server-side behind
    # the 307 (the same invariant the tunnel link holds — see test_api.py).
    assert "headlamp" not in configured.logs_url

    # SAMPLE_CONFIG carries no headlampLogsUrl — the state this merges into, before the chart tail.
    without_template, cache2, _wsc2 = _store(config, settings, metadata_store)
    cache2.set_pod(env_id, LivePod(phase="Running", ready=True, node_name="srvk8s4"))

    unconfigured = without_template.get(env_id)
    assert unconfigured is not None
    assert unconfigured.logs_url is None


def test_logs_url_is_status_and_worker_cache_independent(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # D171: unlike the tunnel link, the logs link is NOT gated on env status or on a worker-cache
    # entry — logs are exactly what the operator wants for an unhealthy env, which is why the bot
    # renders the link on the setup-failed block. A stopped env with no pod and no cache entry
    # still carries it. Gating this on liveness would silently vanish the link where it matters
    # most, so pin it here.
    logs_config = ControllerConfig.model_validate(
        {**SAMPLE_CONFIG, "headlampLogsUrl": "https://headlamp.home/pods/{env_id}"}
    )
    stopped_id = "e-logs-stopped"
    running_id = "e-logs-running"
    write_env(metadata_store, stopped_id, "pvginkel/DA", manifest=SAMPLE_MANIFEST)
    write_env(metadata_store, running_id, "pvginkel/DA", manifest=SAMPLE_MANIFEST)

    store, cache, wsc = _store(logs_config, settings, metadata_store)
    # running_id gets a pod + a worker-status entry; stopped_id gets neither.
    cache.set_pod(running_id, LivePod(phase="Running", ready=True, node_name="srvk8s4"))
    seed_worker_status(wsc, running_id, tunnel_state="inactive")

    stopped = store.get(stopped_id)
    running = store.get(running_id)
    assert stopped is not None and running is not None
    assert stopped.status != EnvStatus.running  # no pod ⇒ not running
    assert running.status == EnvStatus.running
    assert stopped.logs_url == f"https://kubecoder.home/logs/{stopped_id}"
    assert running.logs_url == f"https://kubecoder.home/logs/{running_id}"
    # …and the tunnel link, which IS cache-gated, is absent on both — the contrast is the point.
    assert stopped.capabilities.code_tunnel.url is None
    assert running.capabilities.code_tunnel.url is None


def test_display_name_projects_when_set(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # TS-02-01 (CT-05): a set name projects onto Environment.name.
    env_id = "pvginkel-da-name"
    write_env(metadata_store, env_id, "pvginkel/DA", manifest=SAMPLE_MANIFEST)
    metadata_store.set_name(env_id, "my-display-name")
    store, _cache, _wsc = _store(config, settings, metadata_store)
    env = store.get(env_id)
    assert env is not None
    assert env.name == "my-display-name"


def test_display_name_is_null_when_unset(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # TS-02-02 (CT-05): an unset name projects as None.
    env_id = "pvginkel-da-noname"
    write_env(metadata_store, env_id, "pvginkel/DA", manifest=SAMPLE_MANIFEST)
    store, _cache, _wsc = _store(config, settings, metadata_store)
    env = store.get(env_id)
    assert env is not None
    assert env.name is None


def test_stopped_environment_has_no_pod(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    env_id = "e-stopped"
    write_env(metadata_store, env_id, "pvginkel/DA", op=EnvOp.stop, manifest=SAMPLE_MANIFEST)
    store, cache, _wsc = _store(config, settings, metadata_store)
    cache.set_service(env_id, LiveService(load_balancer_ip="10.2.1.40"))
    env = store.get(env_id)
    assert env is not None
    assert env.status == EnvStatus.stopped
    assert env.pod is None
    assert env.endpoints.load_balancer_ip == "10.2.1.40"  # IP held even while stopped


def test_provisioning_before_pod_appears(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    write_env(metadata_store, "e-prov", "pvginkel/DA", manifest=SAMPLE_MANIFEST)
    store, _cache, _wsc = _store(config, settings, metadata_store)
    env = store.get("e-prov")
    assert env is not None and env.status == EnvStatus.provisioning
    assert env.endpoints.dns_name == "e-prov.home"  # computed when no Service yet


def test_degraded_without_manifest(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    write_env(metadata_store, "e-bare", "pvginkel/DA")  # no manifest on disk
    store, _cache, _wsc = _store(config, settings, metadata_store)
    env = store.get("e-bare")
    assert env is not None
    assert env.profile == "claude-dev"  # default profile
    assert env.services == [] and env.ports == []
    assert env.capabilities.github.level == GithubLevel.none


# --- the declared repos (slice 238) --------------------------------------------------------
# `Environment.repos` is the primary repo, then each `config.yaml` extra in declared order, read off
# the file on every projection — so it is the same in every status and moves with the file.
_DECLARING_MANIFEST: dict[str, Any] = {
    **SAMPLE_MANIFEST,
    "repos": [
        {"url": "https://github.com/acme/vendor-lib.git", "path": "lib/vendor", "ref": "v2"},
        {"url": "https://github.com/netide/Thing.git", "path": "libs/thing", "shared": True},
        {"url": "https://github.com/pvginkel/Tools.git"},  # path derived from the url: `Tools`
    ],
}


def _declared(url: str, dir: str, *, shared: bool = False, ref: str | None = None) -> DeclaredRepo:
    return DeclaredRepo(url=url, dir=dir, shared=shared, ref=ref)


_PRIMARY_DA = _declared("https://github.com/pvginkel/DA.git", "/work/DA")


def test_repos_lists_the_primary_then_each_declared_extra_in_order(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # The primary leads with `shared: false` and the manifest's own `ref`; the extras follow as
    # written. Every `dir` is the absolute in-pod checkout — a multi-segment `path` stays whole
    # and a shared repo's is its `/work/<path>` mount — never the relative `path` key.
    store, cache, _wsc = _store(config, settings, metadata_store)
    write_env(
        metadata_store,
        "e-repos-stopped",
        "pvginkel/DA",
        op=EnvOp.stop,
        manifest=_DECLARING_MANIFEST,
    )
    write_env(metadata_store, "e-repos-running", "pvginkel/DA", manifest=_DECLARING_MANIFEST)
    cache.set_pod("e-repos-running", LivePod(phase="Running", ready=True, node_name="srvk8s4"))

    stopped = store.get("e-repos-stopped")
    running = store.get("e-repos-running")
    assert stopped.status == EnvStatus.stopped
    assert running.status == EnvStatus.running
    expected = [
        _declared("https://github.com/pvginkel/DA.git", "/work/DA", ref="develop"),
        _declared("https://github.com/acme/vendor-lib.git", "/work/lib/vendor", ref="v2"),
        _declared("https://github.com/netide/Thing.git", "/work/libs/thing", shared=True),
        _declared("https://github.com/pvginkel/Tools.git", "/work/Tools"),
    ]
    assert stopped.repos == expected
    assert running.repos == expected


def test_the_primary_repos_url_is_the_one_the_controller_clones(
    settings: Settings, metadata_store: MetadataStore
) -> None:
    # The primary has no url in `config.yaml`: it is the controller's own clone url, on the
    # deployment's `github.cloneHost`.
    config = ControllerConfig.model_validate(
        {**SAMPLE_CONFIG, "github": {**SAMPLE_CONFIG["github"], "cloneHost": "git.example.home"}}
    )
    store, _cache, _wsc = _store(config, settings, metadata_store)
    write_env(metadata_store, "e-clone-host", "pvginkel/DA", manifest=SAMPLE_MANIFEST)

    assert [repo.url for repo in store.get("e-clone-host").repos] == [
        "https://git.example.home/pvginkel/DA.git"
    ]


def test_repos_follow_config_yaml_as_it_stands_now(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # Read live: an extra added to `config.yaml` is listed on the next read, before any restart
    # clones it, and one removed from it leaves the list the same way.
    env_id = "e-repos-live"
    store, _cache, _wsc = _store(config, settings, metadata_store)
    write_env(metadata_store, env_id, "pvginkel/DA", op=EnvOp.stop, manifest=SAMPLE_MANIFEST)
    assert [repo.dir for repo in store.get(env_id).repos] == ["/work/DA"]

    write_env(metadata_store, env_id, "pvginkel/DA", op=EnvOp.stop, manifest=_DECLARING_MANIFEST)
    assert [repo.dir for repo in store.get(env_id).repos] == [
        "/work/DA",
        "/work/lib/vendor",
        "/work/libs/thing",
        "/work/Tools",
    ]

    write_env(metadata_store, env_id, "pvginkel/DA", op=EnvOp.stop, manifest=SAMPLE_MANIFEST)
    assert [repo.dir for repo in store.get(env_id).repos] == ["/work/DA"]


def test_a_manifest_less_env_lists_its_primary_repo_alone(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # Recovery mode never reads the refused file (D205), an absent `config.yaml` is D060's default
    # with no extras, and an invalid one declares nothing readable: each lists the primary alone,
    # with no `ref`, whatever extras the file on disk names.
    store, _cache, _wsc = _store(config, settings, metadata_store)
    write_env(metadata_store, "e-repos-recovery", "pvginkel/DA", manifest=_DECLARING_MANIFEST)
    metadata_store.set_mode("e-repos-recovery", EnvMode.recovery, "refused")
    write_env(metadata_store, "e-repos-absent", "pvginkel/DA")
    write_env(
        metadata_store,
        "e-repos-invalid",
        "pvginkel/DA",
        op=EnvOp.stop,
        manifest={**_DECLARING_MANIFEST, "bogus": 1},
    )

    for env_id in ("e-repos-recovery", "e-repos-absent", "e-repos-invalid"):
        assert store.get(env_id).repos == [_PRIMARY_DA], env_id


def test_get_unknown_returns_none(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    store, _cache, _wsc = _store(config, settings, metadata_store)
    assert store.get("ghost") is None


def test_has_record_calls_absent_only_what_it_confirmed_gone(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # The discriminator `get`'s None does not carry (slice 190): its one caller is the change
    # reconciler's vanish arm, which turns "no projection" into a departure every subscriber acts
    # on. A record it cannot STAT is present too — answering absent on a filesystem fault is the
    # false departure this exists to rule out.
    write_env(metadata_store, "hr-1", "pvginkel/DA", manifest=SAMPLE_MANIFEST)
    store, _cache, _wsc = _store(config, settings, metadata_store)

    assert store.has_record("hr-1") is True
    assert store.has_record("hr-2") is False  # never existed
    assert store.has_record("nodash") is False  # can never name a real env (MetadataStore.read)

    env_dir = metadata_store.env_dir("hr-1")
    env_dir.chmod(0o000)
    try:
        assert store.get("hr-1") is None  # the projection faults...
        assert store.has_record("hr-1") is True  # ...and the record is still there
    finally:
        env_dir.chmod(0o755)

    metadata_store.metadata_path("hr-1").unlink()
    assert store.has_record("hr-1") is False


def test_list_filters_and_sorts(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    write_env(
        metadata_store,
        "e-old",
        "pvginkel/A",
        manifest=SAMPLE_MANIFEST,
        created_at=datetime(2026, 1, 1, tzinfo=UTC),
    )
    write_env(
        metadata_store,
        "e-new",
        "pvginkel/B",
        op=EnvOp.stop,
        manifest=SAMPLE_MANIFEST,
        created_at=datetime(2026, 6, 1, tzinfo=UTC),
    )
    store, _cache, _wsc = _store(config, settings, metadata_store)

    all_envs = store.list()
    assert [e.env_id for e in all_envs.items] == ["e-old", "e-new"]  # sorted by created_at
    assert all_envs.unprojectable == []

    stopped = store.list(status=EnvStatus.stopped)
    assert [e.env_id for e in stopped.items] == ["e-new"]

    by_repo = store.list(repo="pvginkel/A")
    assert [e.env_id for e in by_repo.items] == ["e-old"]


def test_the_projection_carries_the_manager_and_the_list_filters_on_it(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # Slice 250: `managedBy` is the record's manager verbatim, null when none; the filter matches
    # it exactly and combines with `status` and `repo`; the unfiltered list keeps every env.
    write_env(metadata_store, "e-p1", "pvginkel/A", op=EnvOp.stop, managed_by="pilot")
    write_env(metadata_store, "e-p2", "pvginkel/B", managed_by="pilot")
    write_env(metadata_store, "e-m1", "pvginkel/A", op=EnvOp.stop, managed_by="mcp")
    write_env(metadata_store, "e-o1", "pvginkel/A", op=EnvOp.stop)
    store, _cache, _wsc = _store(config, settings, metadata_store)

    def ids(**filters: object) -> set[str]:
        return {e.env_id for e in store.list(**filters).items}  # type: ignore[arg-type]

    assert store.get("e-p1").managed_by == "pilot"
    assert store.get("e-o1").managed_by is None
    assert ids() == {"e-p1", "e-p2", "e-m1", "e-o1"}
    assert ids(managed_by="pilot") == {"e-p1", "e-p2"}
    assert ids(managed_by="mcp") == {"e-m1"}
    assert ids(managed_by="pilot", status=EnvStatus.stopped) == {"e-p1"}
    assert ids(managed_by="pilot", repo="pvginkel/B") == {"e-p2"}
    assert ids(managed_by="Pilot") == set()  # exact: the route, not the store, normalises
    assert ids(managed_by="nobody") == set()


def test_list_names_an_unreadable_record_rather_than_dropping_it(
    config: ControllerConfig,
    settings: Settings,
    metadata_store: MetadataStore,
    caplog: pytest.LogCaptureFixture,
) -> None:
    # #778: `get` answers None for a read fault exactly as it does for a deleted env, and the
    # fleet list used to drop both without a word. A client diffing what it holds against `items`
    # then reads a one-shot EIO as a departure — so the faulted env leaves `items` NAMED, and the
    # decision is in the log at the point it is taken.
    write_env(metadata_store, "eio-1", "pvginkel/A", manifest=SAMPLE_MANIFEST)
    write_env(metadata_store, "ok-1", "pvginkel/B", manifest=SAMPLE_MANIFEST)
    store, _cache, _wsc = _store(config, settings, metadata_store)

    path = metadata_store.metadata_path("eio-1")
    path.chmod(0o000)
    try:
        with caplog.at_level(logging.INFO, logger="kubecoder_controller.store"):
            listing = store.list()
    finally:
        path.chmod(0o600)

    assert [e.env_id for e in listing.items] == ["ok-1"]
    assert listing.unprojectable == ["eio-1"]
    # The line the DECISION is taken at, and the store's own: `MetadataStore._read_bytes` already
    # names the env on the fault, but nothing there knows the env was withheld or under which
    # class, so that line cannot be what closes this.
    withheld = [
        r
        for r in caplog.records
        if r.name == "kubecoder_controller.store" and "eio-1" in r.getMessage()
    ]
    assert [r.levelno for r in withheld] == [logging.WARNING]
    assert "unprojectable" in withheld[0].getMessage()

    # The fault is one-shot: the very next list projects the env again, with nothing held over.
    again = store.list()
    assert [e.env_id for e in again.items] == ["eio-1", "ok-1"]
    assert again.unprojectable == []


def test_list_calls_absent_only_what_it_confirmed_gone(
    config: ControllerConfig,
    settings: Settings,
    metadata_store: MetadataStore,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The other class: a teardown that removes the record between the enumeration and the read.
    # That env is genuinely gone, so it must NOT reach `unprojectable` — a client subtracting the
    # class would then hold a deleted env's card forever — but it is still named in the log.
    write_env(metadata_store, "ok-1", "pvginkel/A", manifest=SAMPLE_MANIFEST)
    store, _cache, _wsc = _store(config, settings, metadata_store)
    monkeypatch.setattr(store._meta, "list_env_ids", lambda: ["ok-1", "torn-down-a1b2c3"])

    with caplog.at_level(logging.INFO, logger="kubecoder_controller.store"):
        listing = store.list()

    assert [e.env_id for e in listing.items] == ["ok-1"]
    assert listing.unprojectable == []
    withheld = [
        r
        for r in caplog.records
        if r.name == "kubecoder_controller.store" and "torn-down-a1b2c3" in r.getMessage()
    ]
    assert [r.levelno for r in withheld] == [logging.INFO]
    assert "absent" in withheld[0].getMessage()


def test_list_leaves_the_unprojectable_class_out_of_the_filters(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # The filters narrow `items` only: an env that did not project carries no field one could
    # read, so withholding it from the class would turn a filtered fetch into a departure the
    # unfiltered one does not report.
    write_env(metadata_store, "eio-1", "pvginkel/A", manifest=SAMPLE_MANIFEST)
    store, _cache, _wsc = _store(config, settings, metadata_store)

    path = metadata_store.metadata_path("eio-1")
    path.chmod(0o000)
    try:
        assert store.list(status=EnvStatus.running).unprojectable == ["eio-1"]
        assert store.list(repo="pvginkel/Z").unprojectable == ["eio-1"]
        assert store.list(managed_by="pilot").unprojectable == ["eio-1"]
    finally:
        path.chmod(0o600)


# --- restart surfacing on the pod block -------------------------------------------------
#
# The reason and exit code are FLAT scalars beside `restart_count` and reach the operator only as
# `environment.restarted`'s own message — never as an issue entry, which only a restart could clear
# (#349). What these three pin is the CONDITION each was written for: the status the projection
# lands on, and the pod block surviving it.


def test_running_pod_with_reason_keeps_running_status(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    env_id = "e-oom"
    write_env(metadata_store, env_id, "pvginkel/DA", manifest=SAMPLE_MANIFEST)
    store, cache, _wsc = _store(config, settings, metadata_store)
    cache.set_pod(
        env_id,
        LivePod(
            phase="Running",
            ready=True,
            node_name="srvk8s4",
            restart_count=1,
            restart_reason="OOMKilled",
            restart_exit_code=137,
            deployment_id=SAMPLE_DEPLOYMENT_ID,  # current worker → no stale-worker warning
        ),
    )
    env = store.get(env_id)
    assert env is not None
    assert env.status == EnvStatus.running  # additive surfacing — status stays running
    # the pod block carries the count AND the two structured facts, and that is the ONLY place the
    # reason sits: the channel files nothing for a restart
    assert env.pod is not None and env.pod.restart_count == 1
    assert (env.pod.restart_reason, env.pod.restart_exit_code) == ("OOMKilled", 137)
    assert env.issues == []


def test_clean_pod_names_no_restart_reason(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    env_id = "e-clean"
    write_env(metadata_store, env_id, "pvginkel/DA", manifest=SAMPLE_MANIFEST)
    store, cache, _wsc = _store(config, settings, metadata_store)
    cache.set_pod(
        env_id,
        LivePod(phase="Running", ready=True, restart_count=0, deployment_id=SAMPLE_DEPLOYMENT_ID),
    )
    env = store.get(env_id)
    assert env is not None and env.pod is not None
    assert env.issues == []
    # a clean pod names no reason on the pod block: a clean exit carries no involuntary cause
    assert (env.pod.restart_reason, env.pod.restart_exit_code) == (None, None)


def test_crashloop_pod_surfaces_reason_despite_non_running_status(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    env_id = "e-crash"
    write_env(metadata_store, env_id, "pvginkel/DA", manifest=SAMPLE_MANIFEST)
    store, cache, _wsc = _store(config, settings, metadata_store)
    cache.set_pod(
        env_id,
        LivePod(
            phase="Running",
            ready=False,  # not ready → provisioning, not running
            restart_count=4,
            restart_reason="CrashLoopBackOff",
        ),
    )
    env = store.get(env_id)
    assert env is not None
    assert env.status == EnvStatus.provisioning
    # the reason surfaces regardless of the derived status — the point this test was written for —
    # and unformatted: an involuntary reason need not report an exit code, so the two fields are
    # independent rather than a pair a consumer can assume complete
    assert env.pod is not None
    assert (env.pod.restart_reason, env.pod.restart_exit_code) == ("CrashLoopBackOff", None)
    assert env.issues == []


# --- slice 044: projection from worker-status cache presence (TS-02) --------------------

_SETUP_BLOB = {
    "overall": "succeeded",
    "steps": [
        {
            "name": "apt-install",
            "command": "apt-get install -y build-essential",
            "status": "succeeded",
            "outputTail": "Setting up build-essential ... done",
        }
    ],
}

_SETUP_RUNNING_BLOB = {
    "overall": "running",
    "steps": [
        {
            "name": "apt-update",
            "command": "apt-get update",
            "status": "succeeded",
            "outputTail": "Reading package lists... Done",
        },
        {
            "name": "apt-install",
            "command": "apt-get install -y build-essential",
            "status": "running",
        },
    ],
}


def test_projection_uses_cache_entry_for_session_tunnel_setup(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # TS-02-01 (CT-02): a running env with a worker-status cache entry projects session
    # (running), tunnel (active + the https redirect link), and the setup blob — all from the
    # in-memory cache, with no network/disk read for worker detail.
    env_id = "e-setup-ok"
    write_env(metadata_store, env_id, "pvginkel/DA", manifest=SAMPLE_MANIFEST)
    store, cache, wsc = _store(config, settings, metadata_store)
    seed_worker_status(
        wsc,
        env_id,
        tunnel_state="active",
        tunnel_url="vscode://vscode-remote/tunnel+abc/work",
        setup=_SETUP_RUNNING_BLOB,
    )
    cache.set_pod(
        env_id,
        LivePod(phase="Running", ready=True, node_name="srvk8s4", restart_count=0),
    )
    env = store.get(env_id)
    assert env is not None
    assert env.capabilities.code_tunnel.state == "active"
    assert (
        env.capabilities.code_tunnel.url
        == f"https://kubecoder.home/environments/{env_id}/tunnel/open"
    )
    assert isinstance(env.setup, SetupStatus)
    assert env.setup.overall == SetupStepStatus.running
    assert [s.name for s in env.setup.steps] == ["apt-update", "apt-install"]
    assert env.setup.steps[0].status == SetupStepStatus.succeeded
    assert env.setup.steps[0].output_tail == "Reading package lists... Done"
    assert env.setup.steps[1].status == SetupStepStatus.running
    assert env.setup.steps[1].output_tail == ""  # default when producer omits it


def test_setup_failed_carries_command_and_output_tail(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # A failed setup blob projects through the cache; an advisory failure never flips the env to
    # error — a ready pod stays running (BND-01).
    env_id = "e-setup-failed"
    write_env(metadata_store, env_id, "pvginkel/DA", manifest=SAMPLE_MANIFEST)
    store, cache, wsc = _store(config, settings, metadata_store)
    seed_worker_status(
        wsc,
        env_id,
        setup={
            "overall": "failed",
            "steps": [
                {
                    "name": "pip-install",
                    "command": "pip install -r requirements.txt",
                    "status": "failed",
                    "outputTail": "ERROR: Could not find a version that satisfies foo",
                },
            ],
        },
    )
    cache.set_pod(
        env_id,
        LivePod(phase="Running", ready=True, node_name="srvk8s4", restart_count=0),
    )
    env = store.get(env_id)
    assert env is not None
    assert env.setup is not None
    assert env.setup.overall == SetupStepStatus.failed
    assert env.status == EnvStatus.running
    failed = env.setup.steps[0]
    assert failed.status == SetupStepStatus.failed
    assert failed.command == "pip install -r requirements.txt"
    assert failed.output_tail == "ERROR: Could not find a version that satisfies foo"


def test_setup_absent_from_entry_projects_none(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # A cache entry whose WorkerStatus carries no setup blob → setup projects None.
    env_id = "e-setup-absent"
    write_env(metadata_store, env_id, "pvginkel/DA", manifest=SAMPLE_MANIFEST)
    store, _cache, wsc = _store(config, settings, metadata_store)
    seed_worker_status(wsc, env_id)
    env = store.get(env_id)
    assert env is not None
    assert env.setup is None


def test_setup_running_tracks_the_workers_finality_claim(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # 164 CT-P1-02: the projected flag is the worker's `setupFinal` claim inverted — an entry that
    # has not claimed finality is a sequence still running, and the claim landing flips it back.
    env_id = "e-setup-running"
    write_env(metadata_store, env_id, "pvginkel/DA", manifest=SAMPLE_MANIFEST)
    store, cache, wsc = _store(config, settings, metadata_store)
    seed_worker_status(wsc, env_id, setup=_SETUP_RUNNING_BLOB, setup_final=False)
    cache.set_pod(env_id, LivePod(phase="Running", ready=True, node_name="srvk8s4"))
    env = store.get(env_id)
    assert env is not None
    assert env.setup_running is True

    seed_worker_status(wsc, env_id, setup=_SETUP_BLOB, setup_final=True)
    env = store.get(env_id)
    assert env is not None
    assert env.setup_running is False


def test_setup_running_is_not_derived_from_setup_overall(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # 164 CT-P1-03: `setup.overall` reads `succeeded` in every gap between one step's outcome and
    # the next step being appended, which is why the worker carries finality as a field of its own.
    # A blob claiming `succeeded` while the worker withholds the claim still projects RUNNING.
    env_id = "e-setup-gap"
    write_env(metadata_store, env_id, "pvginkel/DA", manifest=SAMPLE_MANIFEST)
    store, cache, wsc = _store(config, settings, metadata_store)
    seed_worker_status(wsc, env_id, setup=_SETUP_BLOB, setup_final=False)
    cache.set_pod(env_id, LivePod(phase="Running", ready=True, node_name="srvk8s4"))
    env = store.get(env_id)
    assert env is not None
    assert env.setup is not None
    assert env.setup.overall == SetupStepStatus.succeeded
    assert env.setup_running is True


def test_setup_running_is_false_without_a_cache_entry(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # 164 CT-P1-04: worker-derived detail is presence-gated, and the neighbouring blob answers that
    # by going absent. A boolean cannot: an env the controller holds no worker status for runs no
    # setup sequence, so the flag is an ANSWER (false), never a stale true carried over an eviction.
    env_id = "e-setup-no-entry"
    write_env(metadata_store, env_id, "pvginkel/DA", op=EnvOp.stop, manifest=SAMPLE_MANIFEST)
    store, _cache, _wsc = _store(config, settings, metadata_store)
    env = store.get(env_id)
    assert env is not None
    assert env.status == EnvStatus.stopped
    assert env.setup is None
    assert env.setup_running is False


def test_projection_absent_cache_entry_yields_no_worker_detail(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # TS-02-02 (CT-05): a stopped env with NO worker-status cache entry projects no worker
    # detail at all — tunnel state the 'inactive' default, tunnel url None, setup None. The stray
    # "Setup succeeded" on a stopped env is now structurally impossible.
    env_id = "e-no-entry"
    write_env(metadata_store, env_id, "pvginkel/DA", op=EnvOp.stop, manifest=SAMPLE_MANIFEST)
    store, _cache, _wsc = _store(config, settings, metadata_store)
    env = store.get(env_id)
    assert env is not None
    assert env.status == EnvStatus.stopped
    assert env.capabilities.code_tunnel.state == "inactive"
    assert env.capabilities.code_tunnel.url is None
    assert env.setup is None


def test_setup_not_suppressed_by_status_when_entry_present(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # TS-02-06 (CT-06): an env whose derived status is stopping (op=stop with the pod still
    # present) but which STILL holds a cache entry projects the setup from the entry — there is
    # no _SETUP_SUPPRESSED_STATUSES gate any more. Absence is presence-driven only.
    env_id = "e-stopping-entry"
    write_env(metadata_store, env_id, "pvginkel/DA", op=EnvOp.stop, manifest=SAMPLE_MANIFEST)
    store, cache, wsc = _store(config, settings, metadata_store)
    seed_worker_status(wsc, env_id, setup=_SETUP_BLOB)
    cache.set_pod(env_id, LivePod(phase="Running", ready=True, node_name="srvk8s4"))
    env = store.get(env_id)
    assert env is not None
    assert env.status == EnvStatus.stopping
    assert env.setup is not None  # presence-derived: the live entry projects, status ignored
    assert env.setup.overall == SetupStepStatus.succeeded


def test_updated_at_is_max_created_and_started_no_worker_term(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # TS-02-04 (CT-01): updated_at == max(created_at, pod.started_at); the worker has no
    # updatedAt term any more, so a cache entry never influences updated_at.
    env_id = "e-updated"
    created = datetime(2026, 6, 18, 9, 0, tzinfo=UTC)
    started = created + timedelta(hours=1)
    write_env(metadata_store, env_id, "pvginkel/DA", manifest=SAMPLE_MANIFEST, created_at=created)
    store, cache, wsc = _store(config, settings, metadata_store)
    seed_worker_status(wsc, env_id)
    cache.set_pod(
        env_id, LivePod(phase="Running", ready=True, node_name="srvk8s4", started_at=started)
    )
    env = store.get(env_id)
    assert env is not None
    assert env.updated_at == started  # the later of created_at / started_at, no worker term


# --- last_env_activity (slice 243) -------------------------------------------------------

_LAST_USED = datetime(2026, 10, 8, 21, 14, 3, tzinfo=UTC)


def test_last_env_activity_reads_now_while_the_worker_says_in_use(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # In use, the field is the instant of this projection — not the recorded value, not the
    # worker's own `lastUsedAt` — and the projection says it was in use.
    env_id = "e-in-use"
    write_env(metadata_store, env_id, "pvginkel/DA", manifest=SAMPLE_MANIFEST)
    metadata_store.record_activity(env_id, _LAST_USED)
    store, cache, wsc = _store(config, settings, metadata_store)
    seed_worker_status(wsc, env_id, in_use=True, last_used_at=_LAST_USED)
    cache.set_pod(env_id, LivePod(phase="Running", ready=True, node_name="srvk8s4"))

    before = datetime.now(UTC)
    projection = store.project(env_id)
    after = datetime.now(UTC)

    assert projection is not None and projection.in_use is True
    stamp = projection.environment.last_env_activity
    assert stamp is not None and before <= stamp <= after


@pytest.mark.parametrize("live", [True, False], ids=["out-of-use", "stopped"])
@pytest.mark.parametrize("recorded", [_LAST_USED, None], ids=["recorded", "nothing-recorded"])
def test_last_env_activity_out_of_use_is_the_recorded_value(
    config: ControllerConfig,
    settings: Settings,
    metadata_store: MetadataStore,
    live: bool,
    recorded: datetime | None,
) -> None:
    # Out of use — a live status saying so, or none at all, as a stopped env has — the field is
    # the metadata record's value, null when nothing is recorded. The worker's own `lastUsedAt`
    # does not feed the projection: the record does, once a pull has folded it in.
    env_id = "e-idle"
    write_env(metadata_store, env_id, "pvginkel/DA", manifest=SAMPLE_MANIFEST)
    if recorded is not None:
        metadata_store.record_activity(env_id, recorded)
    store, _cache, wsc = _store(config, settings, metadata_store)
    if live:
        seed_worker_status(wsc, env_id, last_used_at=_LAST_USED + timedelta(hours=1))

    projection = store.project(env_id)

    assert projection is not None and projection.in_use is False
    assert projection.environment.last_env_activity == recorded
    assert store.get(env_id) == projection.environment


def test_the_listing_carries_last_env_activity_and_updated_at_ignores_it(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # The list rows the fleet tools read carry the same field a single read does, and `updatedAt`
    # stays the pod/creation stamp it was: a recorded use never moves it.
    created = datetime(2026, 6, 18, 9, 0, tzinfo=UTC)
    write_env(metadata_store, "e-l1", "pvginkel/DA", manifest=SAMPLE_MANIFEST, created_at=created)
    write_env(
        metadata_store,
        "e-l2",
        "pvginkel/DA",
        manifest=SAMPLE_MANIFEST,
        created_at=created + timedelta(minutes=1),
    )
    metadata_store.record_activity("e-l1", _LAST_USED)
    store, _cache, wsc = _store(config, settings, metadata_store)
    seed_worker_status(wsc, "e-l2", in_use=True)

    items = store.list().items
    by_id = {p.environment.env_id: p for p in store.projections()}

    assert [e.env_id for e in items] == ["e-l1", "e-l2"]
    assert items[0].last_env_activity == _LAST_USED
    assert items[0].updated_at == created
    assert items[1].last_env_activity is not None and items[1].last_env_activity > _LAST_USED
    assert (by_id["e-l1"].in_use, by_id["e-l2"].in_use) == (False, True)


def test_no_disk_worker_status_read_path_remains() -> None:
    # TS-02-05 (CT-01): the off-disk read path is fully deleted — no constant, dataclass, or
    # loader symbols survive on the store module.
    for symbol in (
        "WORKER_STATUS_RELPATH",
        "WorkerStatusSnapshot",
        "_parse_dt",
        "_SETUP_SUPPRESSED_STATUSES",
    ):
        assert not hasattr(store_module, symbol), f"{symbol} survived the slice-044 cleanup"
    assert not hasattr(EnvironmentStore, "_load_worker_status")
    assert not hasattr(EnvironmentStore, "_load_setup")


# --- slice 012: URL derivation across the new PortType set (TS-04) ----------------------


def test_application_port_url_matrix(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # TS-04-01: http/https get a URL; the three L4 types (tcp/udp/tcp/udp) get none.
    env_id = "e-ports"
    manifest = {
        **SAMPLE_MANIFEST,
        "ports": [
            {"name": "web", "port": 5000, "type": "http"},
            {"name": "sec", "port": 5443, "type": "https"},
            {"name": "raw", "port": 6000, "type": "tcp"},
            {"name": "dgram", "port": 7000, "type": "udp"},
            {"name": "dual", "port": 8000, "type": "tcp/udp"},
        ],
        "services": [],
    }
    write_env(metadata_store, env_id, "pvginkel/DA", manifest=manifest)
    store, _cache, _wsc = _store(config, settings, metadata_store)

    env = store.get(env_id)
    assert env is not None
    by_name = {p.name: p for p in env.ports}
    assert by_name["web"].type == PortType.http
    assert by_name["web"].url == f"http://{env_id}.home:5000"
    assert by_name["sec"].url == f"https://{env_id}.home:5443"
    assert by_name["raw"].type == PortType.tcp
    assert by_name["raw"].url is None
    assert by_name["dgram"].type == PortType.udp
    assert by_name["dgram"].url is None
    assert by_name["dual"].type == PortType.tcp_udp
    assert by_name["dual"].url is None


def test_service_exposed_port_url_matrix(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # TS-04-02: an exposed service port's URL is derived from the catalog ServicePort.type — URL
    # only for http/https; an exposed port absent from the catalog defaults to tcp (no URL).
    cfg = ControllerConfig.model_validate(
        {
            **SAMPLE_CONFIG,
            "services": {
                **SAMPLE_CONFIG["services"],
                "edge": {
                    "container": {
                        "name": "edge",
                        "image": "registry:5000/edge:latest",
                        "resources": {"limits": {"memory": "256Mi"}},
                    },
                    "ports": [
                        {"port": 8080, "type": "http"},
                        {"port": 8443, "type": "https"},
                        {"port": 6000, "type": "tcp"},
                        {"port": 7000, "type": "udp"},
                        {"port": 9000, "type": "tcp/udp"},
                    ],
                },
            },
        }
    )
    env_id = "e-svc-ports"
    manifest = {
        **SAMPLE_MANIFEST,
        # expose all five typed ports plus 1234 which is absent from the catalog → defaults tcp
        "services": [{"use": "edge", "expose": [8080, 8443, 6000, 7000, 9000, 1234]}],
        "ports": [],
    }
    write_env(metadata_store, env_id, "pvginkel/DA", manifest=manifest)
    store, _cache, _wsc = _store(cfg, settings, metadata_store)

    env = store.get(env_id)
    assert env is not None
    edge = next(s for s in env.services if s.name == "edge")
    by_port = {p.port: p for p in edge.exposed_ports}
    assert by_port[8080].type == PortType.http
    assert by_port[8080].url == f"http://{env_id}.home:8080"
    assert by_port[8443].url == f"https://{env_id}.home:8443"
    assert by_port[6000].type == PortType.tcp and by_port[6000].url is None
    assert by_port[7000].type == PortType.udp and by_port[7000].url is None
    assert by_port[9000].type == PortType.tcp_udp and by_port[9000].url is None
    # absent from the catalog → defaults to tcp, no URL
    assert by_port[1234].type == PortType.tcp and by_port[1234].url is None


# --- HTTPS edge-offload URL derivation (slice 026, CT-07; TS-09) ------------------------


def test_offloaded_http_port_url_is_https_edge_host(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # TS-09-01: an offloaded http port's URL is https://<port-name>.<env-id>.home (no :port);
    # a non-offloaded http port on the same env keeps http://<env-id>.home:<port>.
    env_id = "e-offload"
    manifest = {
        **SAMPLE_MANIFEST,
        "ports": [
            {"name": "web", "port": 5000, "type": "http", "sslOffload": True},
            {"name": "plain", "port": 6000, "type": "http"},
        ],
        "services": [],
    }
    write_env(metadata_store, env_id, "pvginkel/DA", manifest=manifest)
    store, _cache, _wsc = _store(config, settings, metadata_store)

    env = store.get(env_id)
    assert env is not None
    by_name = {p.name: p for p in env.ports}
    assert by_name["web"].url == f"https://web.{env_id}.home"  # https, no :port
    assert by_name["plain"].url == f"http://{env_id}.home:6000"  # unchanged


def test_offloaded_url_matches_front_service_server_name(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # The offloaded host equals the front-Service server-name exactly (shared naming helper).
    env_id = "e-shared"
    manifest = {
        **SAMPLE_MANIFEST,
        "ports": [{"name": "web", "port": 5000, "type": "http", "sslOffload": True}],
        "services": [],
    }
    write_env(metadata_store, env_id, "pvginkel/DA", manifest=manifest)
    store, _cache, _wsc = _store(config, settings, metadata_store)

    env = store.get(env_id)
    web = next(p for p in env.ports if p.name == "web")
    assert web.url == f"https://{naming.offload_host(env_id, 'web', dns_suffix='home')}"


def test_catalog_exposed_port_url_unchanged_by_offload_param(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # TS-09-05 (Minor-4 non-interference): a service-catalog exposed http port's URL is unchanged
    # by this slice — service_exposed_ports derives a catalog port's URL with NO offload host
    # (catalog ports are never offloadable), so its URL stays http://<dns>:<port>.
    env_id = "e-catalog"
    write_env(metadata_store, env_id, "pvginkel/DA", manifest=SAMPLE_MANIFEST)
    store, _cache, _wsc = _store(config, settings, metadata_store)

    env = store.get(env_id)
    minio = next(s for s in env.services if s.name == "minio")
    assert minio.exposed_ports[0].url == f"http://{env_id}.home:9000"


def test_tunnel_capability_is_projected_from_the_deployment_block(
    settings: Settings, metadata_store: MetadataStore
) -> None:
    # Slice 171: both `capabilities.codeTunnel.enabled` and `.autoStart` mirror
    # `controllerConfig.codeTunnel` and nothing else — no manifest and no profile feeds either, so
    # they are identical on every env in a snapshot. SAMPLE_CONFIG declares no block, which is the
    # default-off half; `enabled` is what a consumer gates its tunnel control on.
    env_id = "e-tunnel-auto-start"
    write_env(metadata_store, env_id, "pvginkel/DA", manifest=SAMPLE_MANIFEST)
    off, _cache, _wsc = _store(
        ControllerConfig.model_validate(SAMPLE_CONFIG), settings, metadata_store
    )
    env = off.get(env_id)
    assert env is not None
    assert env.capabilities.code_tunnel.enabled is False
    assert env.capabilities.code_tunnel.auto_start is False

    on, _cache, _wsc = _store(
        ControllerConfig.model_validate(
            {**SAMPLE_CONFIG, "codeTunnel": {"enabled": True, "autoStart": True}}
        ),
        settings,
        metadata_store,
    )
    env = on.get(env_id)
    assert env is not None
    assert env.capabilities.code_tunnel.enabled is True
    assert env.capabilities.code_tunnel.auto_start is True


# --- slice 027: code_tunnel.url projection is the https redirect link (D089) ------------


def test_code_tunnel_url_is_https_link_when_worker_has_raw_url(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # TS-03-01: an active worker tunnel (raw vscode:// url) projects the https redirect link, NOT
    # the raw vscode:// value (CT-04 snapshot half + CT-05 projection half — no loop).
    env_id = "e-tunnel-active"
    write_env(metadata_store, env_id, "pvginkel/DA", manifest=SAMPLE_MANIFEST)
    store, cache, wsc = _store(config, settings, metadata_store)
    seed_worker_status(
        wsc,
        env_id,
        tunnel_state="active",
        tunnel_url="vscode://vscode-remote/tunnel+abc/work",
    )
    cache.set_pod(env_id, LivePod(phase="Running", ready=True, node_name="srvk8s4"))
    env = store.get(env_id)
    assert env is not None
    assert env.capabilities.code_tunnel.state == "active"
    assert (
        env.capabilities.code_tunnel.url
        == f"https://kubecoder.home/environments/{env_id}/tunnel/open"
    )
    assert not env.capabilities.code_tunnel.url.startswith("vscode://")


def test_tunnel_url_present_only_when_cache_entry_has_raw_url(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # TS-02-03: url is None when the cache entry's raw code_tunnel.url is absent; it is the https
    # redirect link (not the raw vscode://) when the entry carries one; and an env with NO cache
    # entry at all also projects url None.
    inactive_id = "e-tunnel-inactive"
    write_env(metadata_store, inactive_id, "pvginkel/DA", manifest=SAMPLE_MANIFEST)
    active_id = "e-tunnel-active2"
    write_env(metadata_store, active_id, "pvginkel/DA", manifest=SAMPLE_MANIFEST)
    no_entry_id = "e-tunnel-no-entry"
    write_env(metadata_store, no_entry_id, "pvginkel/DA", manifest=SAMPLE_MANIFEST)

    store, _cache, wsc = _store(config, settings, metadata_store)
    seed_worker_status(wsc, inactive_id, tunnel_state="inactive")
    seed_worker_status(
        wsc,
        active_id,
        tunnel_state="active",
        tunnel_url="vscode://vscode-remote/tunnel+abc/work",
    )

    inactive = store.get(inactive_id)
    active = store.get(active_id)
    no_entry = store.get(no_entry_id)
    assert inactive is not None and inactive.capabilities.code_tunnel.url is None
    assert active is not None
    assert (
        active.capabilities.code_tunnel.url
        == f"https://kubecoder.home/environments/{active_id}/tunnel/open"
    )
    assert no_entry is not None and no_entry.capabilities.code_tunnel.url is None


# --- slice 031: curated status_reason projection (Concern C, TS-05/TS-06) ---------------


def _pulling_pod(image: str | None = "registry:5000/foo:latest") -> LivePod:
    return LivePod(phase="Pending", ready=False, waiting_reason="Pulling", waiting_image=image)


def test_curated_status_reason_downloading(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # TS-05-01: a not-ready pull-waiting pod → "Downloading <image>" (curated phrase + image,
    # not the bare "Pulling" token); the derived status stays the existing pending one.
    env_id = "e-pull"
    write_env(metadata_store, env_id, "pvginkel/DA", manifest=SAMPLE_MANIFEST)
    store, cache, _wsc = _store(config, settings, metadata_store)
    cache.set_pod(env_id, _pulling_pod())
    env = store.get(env_id)
    assert env is not None
    assert env.status == EnvStatus.provisioning
    assert env.status_reason == "Downloading registry:5000/foo:latest"


def test_status_reason_names_a_digest_composed_image_by_its_tag(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # Slice 231 (D274): a facility image the controller composed at a digest is still reported as
    # the repository and tag its catalog entry wrote — never the digest.
    env_id = "e-pull-digest"
    write_env(metadata_store, env_id, "pvginkel/DA", manifest=SAMPLE_MANIFEST)
    store, cache, _wsc = _store(config, settings, metadata_store)
    pod = {
        "metadata": {
            "annotations": {CATALOG_IMAGES_ANNOTATION: '{"dev": "registry:5000/foo:latest"}'}
        },
        "spec": {},
        "status": {
            "phase": "Pending",
            "container_statuses": [
                {
                    "name": "dev",
                    "image": "registry:5000/foo@sha256:" + "b" * 64,
                    "state": {"waiting": {"reason": "Pulling"}},
                }
            ],
        },
    }
    cache.set_pod(env_id, live_pod_from_obj(pod))
    env = store.get(env_id)
    assert env is not None
    assert env.status_reason == "Downloading registry:5000/foo:latest"


def test_curated_status_reason_pull_failed(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # TS-05-02: ImagePullBackOff / ErrImagePull → "Image pull failed: <image>".
    for token in ("ImagePullBackOff", "ErrImagePull"):
        env_id = f"e-pullfail-{token.lower()}"
        write_env(metadata_store, env_id, "pvginkel/DA", manifest=SAMPLE_MANIFEST)
        store, cache, _wsc = _store(config, settings, metadata_store)
        cache.set_pod(
            env_id,
            LivePod(
                phase="Pending",
                ready=False,
                waiting_reason=token,
                waiting_image="registry:5000/bar:1.2",
            ),
        )
        env = store.get(env_id)
        assert env is not None
        assert env.status_reason == "Image pull failed: registry:5000/bar:1.2"


def test_curated_status_reason_starting_pod(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # TS-05-03: ContainerCreating / PodInitializing, a pull reason with NO image, and a
    # not-ready container with no waiting reason all fall back to "Starting pod".
    pods = [
        LivePod(phase="Pending", ready=False, waiting_reason="ContainerCreating"),
        LivePod(phase="Pending", ready=False, waiting_reason="PodInitializing"),
        # a pull reason with NO image must not produce "Downloading None".
        LivePod(phase="Pending", ready=False, waiting_reason="Pulling", waiting_image=None),
        LivePod(phase="Pending", ready=False, waiting_reason="ImagePullBackOff"),
        # a not-ready container with no informative waiting reason at all.
        LivePod(phase="Pending", ready=False),
    ]
    for index, pod in enumerate(pods):
        env_id = f"e-starting-{index}"
        write_env(metadata_store, env_id, "pvginkel/DA", manifest=SAMPLE_MANIFEST)
        store, cache, _wsc = _store(config, settings, metadata_store)
        cache.set_pod(env_id, pod)
        env = store.get(env_id)
        assert env is not None
        assert env.status == EnvStatus.provisioning
        assert env.status_reason == "Starting pod"


def test_curated_status_reason_none_for_ready_env(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # TS-05-04: a ready/running env (no recorded error) carries no live-pod rider.
    env_id = "e-ready-norider"
    write_env(metadata_store, env_id, "pvginkel/DA", manifest=SAMPLE_MANIFEST)
    store, cache, _wsc = _store(config, settings, metadata_store)
    cache.set_pod(env_id, LivePod(phase="Running", ready=True, node_name="srvk8s4"))
    env = store.get(env_id)
    assert env is not None
    assert env.status == EnvStatus.running
    assert env.status_reason is None


def test_curated_status_reason_none_for_failed_pod(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # TS-05-07: a phase=Failed pod (derived status error) with NO recorded error and ready=False
    # gets NO "Starting pod" rider — the gate is the derived pending status, not pod.ready.
    env_id = "e-failed-norider"
    write_env(metadata_store, env_id, "pvginkel/DA", manifest=SAMPLE_MANIFEST)
    store, cache, _wsc = _store(config, settings, metadata_store)
    cache.set_pod(
        env_id,
        LivePod(phase="Failed", ready=False, waiting_reason="ContainerCreating"),
    )
    env = store.get(env_id)
    assert env is not None
    assert env.status == EnvStatus.error
    assert env.status_reason is None


def test_curated_status_reason_recorded_error_wins(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # TS-05-05: a recorded error's detail wins over the curated pull-waiting phrase.
    from kubecoder_contracts import EnvIssue, IssueSeverity

    env_id = "e-error-and-pull"
    write_env(metadata_store, env_id, "pvginkel/DA", manifest=SAMPLE_MANIFEST)
    metadata_store.append_issue(
        env_id,
        EnvIssue(
            severity=IssueSeverity.error,
            title="boom",
            detail="bring-up exploded",
            time=datetime.now(UTC),
        ),
    )
    store, cache, _wsc = _store(config, settings, metadata_store)
    cache.set_pod(env_id, _pulling_pod())
    env = store.get(env_id)
    assert env is not None
    assert env.status == EnvStatus.error
    assert env.status_reason == "bring-up exploded"


def test_curated_status_reason_init_container_pull(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # TS-05-06: the init-container pull case (LivePod carries the init container's pull state)
    # projects "Downloading <image>".
    env_id = "e-init-pull"
    write_env(metadata_store, env_id, "pvginkel/DA", manifest=SAMPLE_MANIFEST)
    store, cache, _wsc = _store(config, settings, metadata_store)
    cache.set_pod(
        env_id,
        LivePod(
            phase="Pending",
            ready=False,
            waiting_reason="Pulling",
            waiting_image="registry:5000/init:latest",
        ),
    )
    env = store.get(env_id)
    assert env is not None
    assert env.status == EnvStatus.provisioning
    assert env.status_reason == "Downloading registry:5000/init:latest"


def test_pull_waiting_pod_still_derives_pending_status(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # TS-06-01: a pull-waiting pod still derives the existing pending status (provisioning for
    # create, starting for start) — the curated rider is a projection field, not a new status.
    write_env(metadata_store, "e-pull-create", "pvginkel/DA", manifest=SAMPLE_MANIFEST)
    write_env(
        metadata_store, "e-pull-start", "pvginkel/DA", op=EnvOp.start, manifest=SAMPLE_MANIFEST
    )
    store, cache, _wsc = _store(config, settings, metadata_store)
    cache.set_pod("e-pull-create", _pulling_pod())
    cache.set_pod("e-pull-start", _pulling_pod())
    create_env = store.get("e-pull-create")
    start_env = store.get("e-pull-start")
    assert create_env is not None and create_env.status == EnvStatus.provisioning
    assert start_env is not None and start_env.status == EnvStatus.starting


# --- CT-01: codeTunnel.state enum passthrough is byte-identical (TS-CT-01) ---------------


def test_code_tunnel_state_serializes_byte_identical_per_member(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # TS-CT-01-01: for every TunnelState member, the worker-derived tunnel state projects onto
    # surface-① as the member's raw slug — byte-identical to the pre-change ``str(...)`` output.
    for member in TunnelState:
        env_id = f"e-tunnel-{member.value}"
        write_env(metadata_store, env_id, "pvginkel/DA", manifest=SAMPLE_MANIFEST)
        store, _cache, wsc = _store(config, settings, metadata_store)
        seed_worker_status(wsc, env_id, tunnel_state=member.value)
        env = store.get(env_id)
        assert env is not None
        assert env.capabilities.code_tunnel.state is member
        dumped = json.loads(env.model_dump_json(by_alias=True))
        assert dumped["capabilities"]["codeTunnel"]["state"] == member.value


def test_code_tunnel_state_defaults_to_inactive_without_worker(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # TS-CT-01-02: no worker-status cache entry (ws is None) → the codeTunnel.state serializes to
    # the "inactive" slug.
    env_id = "e-tunnel-no-worker"
    write_env(metadata_store, env_id, "pvginkel/DA", manifest=SAMPLE_MANIFEST)
    store, _cache, _wsc = _store(config, settings, metadata_store)
    env = store.get(env_id)
    assert env is not None
    assert env.capabilities.code_tunnel.state is TunnelState.inactive
    dumped = json.loads(env.model_dump_json(by_alias=True))
    assert dumped["capabilities"]["codeTunnel"]["state"] == "inactive"


# --- slice 058: dead-weight detection injection (TS-08, CT-10/CT-11/Q5, D122) -----------
#
# Slice 103 retired the `dead_weight_copies` wire field, so these read the DETECTION's two surviving
# surfaces instead: the issue entry's prose (which names the copies) and `cleanup_pending`. What
# each test pins — which copies are detected, for which envs, and under what fault isolation — is
# unchanged; only the field they read it through moved.

_SHARED_REPO = {"url": "https://github.com/netide/Thing.git", "path": "libs/thing", "shared": True}


def _project_root(metadata_store, env_id):
    return metadata_store.env_dir(env_id).parent.parent  # <root>/<slug>


def test_get_reports_shadowed_copy(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # TS-08-01 (CT-10): store.get reports the shadowed dead-weight copy on the snapshot — now as an
    # issue entry naming it, plus the flag that carries the action.
    write_env(metadata_store, "proj-a1b2c3", "ns/Repo", manifest={"repos": [_SHARED_REPO]})
    (metadata_store.env_dir("proj-a1b2c3") / "work" / "libs" / "thing" / ".git").mkdir(parents=True)
    store, _c, _w = _store(config, settings, metadata_store)

    env = store.get("proj-a1b2c3")

    assert env.cleanup_pending is True
    assert len(env.issues) == 1
    assert "netide/Thing" in env.issues[0].detail  # the detected copy is named to the operator


def test_list_reports_orphaned_on_every_project_env(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # TS-08-02 (CT-11/Q5): an orphaned clone no env of the project marks shared is reported on
    # EVERY env of the project (a project resource has no per-env attribution).
    write_env(metadata_store, "proj-a1b2c3", "ns/Repo", manifest={"repos": []})
    write_env(metadata_store, "proj-b4c5d6", "ns/Repo", manifest={"repos": []})
    (_project_root(metadata_store, "proj-a1b2c3") / "repos" / "netide-thing" / ".git").mkdir(
        parents=True
    )
    store, _c, _w = _store(config, settings, metadata_store)

    envs = {e.env_id: e for e in store.list().items}

    # the orphaned clone is reported on EVERY env of the project — the per-env attribution the
    # field carried is now carried by each env's own channel entry + flag. An orphaned copy's
    # display identity is the clone DIRECTORY name (there is no manifest entry left to parse an
    # owner/Name out of), unlike the shadowed case above.
    for env_id in ("proj-a1b2c3", "proj-b4c5d6"):
        assert envs[env_id].cleanup_pending is True
        assert len(envs[env_id].issues) == 1
        assert "netide-thing" in envs[env_id].issues[0].detail


def test_list_builds_shared_union_once(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # TS-08-05 (Q5): the shared-union is built ONCE per list request, not once per env.
    for i in range(4):
        write_env(metadata_store, f"proj-env{i:02d}0", "ns/Repo", manifest={"repos": []})
    store, _c, _w = _store(config, settings, metadata_store)
    calls = {"n": 0}
    original = store._detector.build_index

    def counting(env_ids):
        calls["n"] += 1
        return original(env_ids)

    store._detector.build_index = counting  # type: ignore[method-assign]

    store.list()

    assert calls["n"] == 1  # exactly one union build for the whole list


def test_list_fault_isolated_per_env(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # TS-08-04 (Q5): a corrupt on-disk manifest degrades only THAT env's dead-weight detection to
    # nothing-reported and never blanks/crashes the list; a healthy env's shadowed copy is still
    # reported. The fail-safe is the point: the corrupt env must not claim leftover copies it could
    # not actually verify, and must not suppress the healthy env's real one.
    write_env(metadata_store, "proj-a1b2c3", "ns/Repo", manifest={"repos": [_SHARED_REPO]})
    (metadata_store.env_dir("proj-a1b2c3") / "work" / "libs" / "thing" / ".git").mkdir(parents=True)
    # A sibling env with a corrupt manifest → its manifest read fails (projected degraded).
    write_env(metadata_store, "proj-b4c5d6", "ns/Repo")
    bad = metadata_store.env_dir("proj-b4c5d6") / "work" / "Repo" / ".kubecoder" / "config.yaml"
    bad.parent.mkdir(parents=True)
    bad.write_text("this: is: not valid: [", encoding="utf-8")
    store, _c, _w = _store(config, settings, metadata_store)

    envs = {e.env_id: e for e in store.list().items}

    assert len(envs) == 2  # the list is intact
    # the corrupt env degrades to reporting nothing — no entry, and no action offered for a
    # detection that never ran
    assert envs["proj-b4c5d6"].issues == []
    assert envs["proj-b4c5d6"].cleanup_pending is False
    # NOTE: proj-b's unreadable manifest makes the project union incomplete, so orphaned is
    # suppressed project-wide — but the shadowed copy (per-env) is still reported for the healthy A.
    assert envs["proj-a1b2c3"].cleanup_pending is True
    assert "netide/Thing" in envs["proj-a1b2c3"].issues[0].detail


# --- slice 103: the stored issue list is read as an ERROR gate, not a presence gate -----
#
# `_curated_status_reason` and `derive_status(..., errored=)` are two of the nine sites that used to
# ask "is there a recorded error". Both now resolve through `EnvMetadata.has_error` / `latest_error`
# — an `error`-severity entry — and NOT "the list is non-empty". Every fixture in the curation
# tests above is error-only, so both readings pass on them; these are the ones that tell them apart.


def test_a_warning_only_env_keeps_its_curated_bringup_rider(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # CT-32 at store.py's gate — the FIRST site at which a stored warning would change what the
    # operator sees. A healthily-provisioning env that recorded a warning must still get its
    # "Downloading <image>" rider; on the "the list is non-empty" reading it would instead surface
    # the warning's prose as its status_reason and lose the rider entirely.
    env_id = "e-warning-and-pull"
    write_env(metadata_store, env_id, "pvginkel/DA", manifest=SAMPLE_MANIFEST)
    metadata_store.append_issue(
        env_id,
        EnvIssue(
            severity=IssueSeverity.warning,
            title="a service was dropped",
            detail="the 'minio' service is not in the catalog",
        ),
    )
    store, cache, _wsc = _store(config, settings, metadata_store)
    cache.set_pod(env_id, _pulling_pod())

    env = store.get(env_id)
    assert env.status == EnvStatus.provisioning  # NOT error — a warning is not a failure
    assert env.status_reason == "Downloading registry:5000/foo:latest"  # the rider survives


def test_a_warning_only_env_does_not_derive_error(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # CT-32 at `derive_status(..., errored=)`. Same trap, the other gate in this module: a stored
    # warning must not flip the env into `error`.
    env_id = "e-warning-only"
    write_env(metadata_store, env_id, "pvginkel/DA", manifest=SAMPLE_MANIFEST)
    metadata_store.append_issue(env_id, EnvIssue(severity=IssueSeverity.warning, title="degraded"))
    store, cache, _wsc = _store(config, settings, metadata_store)
    cache.set_pod(env_id, LivePod(phase="Running", ready=True))

    assert store.get(env_id).status == EnvStatus.running


def test_status_reason_shows_the_newest_error_not_the_first(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # CT-35, from a MULTI-ERROR fixture. Recording an error was an idempotent overwrite, so "the
    # recorded error" was unambiguous and the card showed the newest by construction; an append
    # makes first-wins and last-wins differ, and a first-wins implementation would surface the
    # OLDER, superseded failure. Two paths reach this with no clear in between — `_teardown`'s
    # handler (an env in `error`, then Deleted, then a failing teardown) and the upgrade roll's
    # `_record_failure`. Every other test in this file records exactly one error, so nothing else
    # distinguishes the two readings.
    env_id = "e-two-errors"
    write_env(metadata_store, env_id, "pvginkel/DA", manifest=SAMPLE_MANIFEST)
    for title, detail in (
        ("environment bring-up failed", "the older failure"),
        ("environment teardown failed", "the newer failure"),
    ):
        metadata_store.append_issue(
            env_id,
            EnvIssue(severity=IssueSeverity.error, title=title, detail=detail),
        )
    store, _cache, _wsc = _store(config, settings, metadata_store)

    env = store.get(env_id)
    assert env.status == EnvStatus.error
    assert env.status_reason == "the newer failure"


def test_a_warning_beneath_an_error_does_not_displace_the_status_reason(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # The two rules meeting: `latest_error` is the newest ERROR, so a later warning does not become
    # the card's explanation. (Reading "the last entry" rather than "the last error" would.)
    env_id = "e-error-then-warning"
    write_env(metadata_store, env_id, "pvginkel/DA", manifest=SAMPLE_MANIFEST)
    metadata_store.append_issue(
        env_id,
        EnvIssue(severity=IssueSeverity.error, title="bring-up failed", detail="the real failure"),
    )
    metadata_store.append_issue(
        env_id,
        EnvIssue(severity=IssueSeverity.warning, title="degraded", detail="not the failure"),
    )
    store, _cache, _wsc = _store(config, settings, metadata_store)

    assert store.get(env_id).status_reason == "the real failure"


def test_a_stored_error_explains_a_stopped_or_deleting_env_without_holding_it_in_error(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # The stored list is NOT inert once the env leaves a bring-up op. `_curated_status_reason` reads
    # `latest_error` unconditionally, ahead of every status gate, so a `stopped` or `deleting` env
    # keeps explaining itself — while `derive_status` answers from the op first, so the entry cannot
    # hold it in `error`. The invariant is one-directional, and both directions are asserted here.
    #
    # The lifecycle drops such an entry at the source (stop/kill run clear rule 4), so an env that
    # reaches the projection `stopped` still carrying one got it from elsewhere — a metadata.json
    # written before that clear existed, say. It must still be explained rather than swallowed, so a
    # later "a stopped env has no failure to report" tidy of the gate would not go unnoticed.
    for env_id, op, expected in (
        ("e-killed", EnvOp.stop, EnvStatus.stopped),
        ("e-deleting", EnvOp.delete, EnvStatus.deleting),
    ):
        write_env(metadata_store, env_id, "pvginkel/DA", op=op, manifest=SAMPLE_MANIFEST)
        metadata_store.append_issue(
            env_id,
            EnvIssue(
                severity=IssueSeverity.error,
                title="environment bring-up failed",
                detail="the explanation the operator keeps",
            ),
        )
        store, _cache, _wsc = _store(config, settings, metadata_store)

        env = store.get(env_id)
        assert env.status == expected  # the op wins — the entry does NOT hold it in `error`…
        assert env.status_reason == "the explanation the operator keeps"  # …and still explains it


# --- the issue channel (slice 103, D165) -----------------------------------------------
#
# `Environment.issues` is assembled per read from TWO families — the stored list and live
# dead-weight detection — plus the ERROR PRODUCER, the failed-phase entry that closes CT-11. These
# tests are the projection's own gate; the stored list's clear lifecycle is task 02's and is pinned
# above.

_SHARED_REPO = {"url": "https://github.com/netide/Thing.git", "path": "libs/thing", "shared": True}


def _manifest_sharing_thing() -> dict:
    return {**SAMPLE_MANIFEST, "repos": [_SHARED_REPO]}


def _leave_shadowed_copy(metadata_store: MetadataStore, env_id: str) -> None:
    """Leave the on-disk dead weight the detector reports as a `shadowed` copy: a leftover
    ``work/<path>/.git`` for a repo the env's manifest now marks `shared` (dead_weight.py)."""
    (metadata_store.env_dir(env_id) / "work" / "libs" / "thing" / ".git").mkdir(parents=True)


def test_a_stored_error_projects_onto_the_channel_as_recorded(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # Family 1: the stored list reaches the wire AS RECORDED — severity and `time` included, since a
    # stored entry knows when its failure actually happened (unlike the live-derived ones below).
    env_id = "e-stored-error"
    recorded_at = datetime(2026, 7, 18, 10, 0, tzinfo=UTC)
    write_env(metadata_store, env_id, "pvginkel/DA", manifest=SAMPLE_MANIFEST)
    metadata_store.append_issue(
        env_id,
        EnvIssue(
            severity=IssueSeverity.error,
            title="Bring-up failed",
            detail="image pull backoff",
            time=recorded_at,
        ),
    )
    store, _cache, _wsc = _store(config, settings, metadata_store)

    env = store.get(env_id)
    assert env.status == EnvStatus.error
    assert len(env.issues) == 1
    assert env.issues[0].severity == IssueSeverity.error
    assert env.issues[0].title == "Bring-up failed"
    assert env.issues[0].detail == "image pull backoff"
    assert env.issues[0].time == recorded_at  # CT-20: a stored time is PRESERVED, not restamped


def test_a_stored_warning_reaches_the_wire_as_a_warning(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # The projection half of the substrate task 02 built for slice 099, exercised from a STORED
    # FIXTURE because 103 ships no warning producer (sliceBoundary). A warning must reach the wire
    # as a warning AND must not be mistaken for a failure: the env still derives its healthy status
    # (`has_error` is an error-severity question, never "the list is non-empty").
    env_id = "e-stored-warning"
    write_env(metadata_store, env_id, "pvginkel/DA", manifest=SAMPLE_MANIFEST)
    metadata_store.append_issue(
        env_id,
        EnvIssue(
            severity=IssueSeverity.warning,
            title="Service degraded",
            detail="minio was skipped",
        ),
    )
    store, cache, _wsc = _store(config, settings, metadata_store)
    cache.set_pod(env_id, LivePod(phase="Running", ready=True, deployment_id=SAMPLE_DEPLOYMENT_ID))

    env = store.get(env_id)
    assert env.status == EnvStatus.running  # a warning does NOT make the env errored
    assert [(i.severity, i.title) for i in env.issues] == [
        (IssueSeverity.warning, "Service degraded")
    ]


def test_a_restarted_pod_files_nothing_on_the_channel(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # #349: an involuntary restart is a TRANSIENT fact, so it files no entry — an entry would sit on
    # the card until something restarted the env, which is the pathology. Its successors are the two
    # `PodInfo` fields asserted here and the bot's standalone restart broadcast that reads them.
    env_id = "e-restart-issue"
    write_env(metadata_store, env_id, "pvginkel/DA", manifest=SAMPLE_MANIFEST)
    store, cache, _wsc = _store(config, settings, metadata_store)
    cache.set_pod(
        env_id,
        LivePod(
            phase="Running",
            ready=True,
            restart_count=1,
            restart_reason="OOMKilled",
            restart_exit_code=137,
            deployment_id=SAMPLE_DEPLOYMENT_ID,  # current worker → no stale-worker warning
        ),
    )

    env = store.get(env_id)
    assert env.status == EnvStatus.running
    assert env.issues == []
    assert env.pod is not None
    assert (env.pod.restart_reason, env.pod.restart_exit_code) == ("OOMKilled", 137)


def test_dead_weight_projects_a_warning_and_sets_cleanup_pending(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # Family 2 + the flag that carries its actionability. The entry itself has no action, so its
    # PROSE is the operator's only route to the function — it must name the copy and convey that an
    # operation removes it, while naming NO control (see below).
    env_id = "proj-a1b2c3"
    write_env(metadata_store, env_id, "netide/Repo", manifest=_manifest_sharing_thing())
    _leave_shadowed_copy(metadata_store, env_id)
    store, cache, _wsc = _store(config, settings, metadata_store)
    cache.set_pod(env_id, LivePod(phase="Running", ready=True, deployment_id=SAMPLE_DEPLOYMENT_ID))

    env = store.get(env_id)
    assert env.cleanup_pending is True
    assert len(env.issues) == 1
    assert env.issues[0].severity == IssueSeverity.warning
    assert env.issues[0].time is None  # live re-derived, so no timestamp (CT-20)
    # Pinned as TEXT, not just presence: one producer feeds two bot surfaces, so the exact wording
    # is the contract. It names the copy and points at the function (qa_log A2)…
    assert env.issues[0].detail == (
        "Left over and no longer used: netide/Thing. Cleaning up this environment removes them."
    )
    # …but names no CONTROL: the same string renders on the env card, which carries no Clean up
    # button (only the proactive notification does), so an imperative naming one would be a lie.
    assert "Clean up" not in env.issues[0].detail


def test_dead_weight_is_re_derived_per_read_not_latched(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # The explicit bound on the amendment: family 2 is LIVE, never tied to startup. A copy
    # the operator has just cleaned up stops being reported on the NEXT READ — not at the next
    # bring-up — and `cleanup_pending` falls with it.
    env_id = "proj-b4c5d6"
    write_env(metadata_store, env_id, "netide/Repo", manifest=_manifest_sharing_thing())
    _leave_shadowed_copy(metadata_store, env_id)
    store, _cache, _wsc = _store(config, settings, metadata_store)
    assert store.get(env_id).cleanup_pending is True

    (metadata_store.env_dir(env_id) / "work" / "libs" / "thing" / ".git").rmdir()

    env = store.get(env_id)
    assert env.cleanup_pending is False
    assert env.issues == []


def test_a_failed_phase_pod_explains_itself(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # THE INVARIANT (CT-11): `status == error` must imply an error-severity entry. This is the path
    # that recorded NOTHING before — the pod reached a Failed phase, so the table derived `error`
    # off the phase while the stored list stayed empty and the card explained nothing. The FOURTH
    # producer closes it, live-derived (no `time`) and without echoing the raw `Failed` token.
    env_id = "e-failed-phase"
    write_env(metadata_store, env_id, "pvginkel/DA", manifest=SAMPLE_MANIFEST)
    store, cache, _wsc = _store(config, settings, metadata_store)
    cache.set_pod(env_id, LivePod(phase="Failed", ready=False))

    env = store.get(env_id)
    assert env.status == EnvStatus.error
    assert env.status_reason is None  # nothing recorded it, so the rider is still silent…
    errors = [i for i in env.issues if i.severity == IssueSeverity.error]
    assert len(errors) == 1  # …and the channel is what explains the env instead
    assert errors[0].time is None
    assert "Failed" not in errors[0].title  # operator's terms, not the raw k8s phase token
    assert "Failed" not in (errors[0].detail or "")
    # A corpse with no readable death token (CT-12): the generic detail, byte-for-byte today's.
    assert errors[0].detail == store_module._FAILED_POD_DETAIL


def test_a_failed_phase_pod_names_the_terminal_cause_when_it_carries_one(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # CT-01, the error producer's enrichment (slice 110): the marker-less gap case — a Failed-phase
    # pod the departure detector recorded no error for (a corpse never observed alive, or a
    # controller restart). Where the corpse carries a death token (`LivePod.death_reason`,
    # `live._death_reason`), this entry NAMES that Kubernetes reported a terminal reason instead of
    # the generic detail — curated, never the raw token (the log dumps the token, departure.py).
    env_id = "e-failed-phase-named"
    write_env(metadata_store, env_id, "pvginkel/DA", manifest=SAMPLE_MANIFEST)
    store, cache, _wsc = _store(config, settings, metadata_store)
    cache.set_pod(env_id, LivePod(phase="Failed", ready=False, death_reason="Shutdown"))

    env = store.get(env_id)
    assert env.status == EnvStatus.error
    errors = [i for i in env.issues if i.severity == IssueSeverity.error]
    assert len(errors) == 1  # the invariant still holds: status==error ⟹ ≥1 error entry
    assert errors[0].time is None  # live-derived, so no timestamp (CT-20)
    assert errors[0].detail == store_module._FAILED_POD_DETAIL_NAMED
    assert "Shutdown" not in errors[0].detail  # curated: the raw token stays off the card
    assert "terminal reason" in errors[0].detail  # …but it names that a cause was reported


def test_a_failed_phase_pod_does_not_double_up_with_a_stored_error(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # The two error producers cannot both fire: `derive_status` short-circuits on the recorded error
    # BEFORE it reads the phase, so a stored error is the reason this env is `error` and the
    # failed-phase entry must stand down rather than append a second, redundant explanation.
    env_id = "e-failed-and-recorded"
    write_env(metadata_store, env_id, "pvginkel/DA", manifest=SAMPLE_MANIFEST)
    metadata_store.append_issue(
        env_id,
        EnvIssue(severity=IssueSeverity.error, title="Bring-up failed", detail="clone failed"),
    )
    store, cache, _wsc = _store(config, settings, metadata_store)
    cache.set_pod(env_id, LivePod(phase="Failed", ready=False))

    env = store.get(env_id)
    assert env.status == EnvStatus.error
    assert [i.title for i in env.issues if i.severity == IssueSeverity.error] == ["Bring-up failed"]


def test_a_wedged_pending_pod_explains_itself(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # CT-02, the error producer's WEDGE branch (slice 110): a Pending pod blocked on a terminal
    # waiting reason derives `error` (status.py) and this entry is what explains it — the
    # invariant (status==error ⟹ ≥1 error entry) now holds for BOTH live shapes. Curated prose:
    # the raw k8s token stays off the card and the remedy is named.
    env_id = "e-wedged-config"
    write_env(metadata_store, env_id, "pvginkel/DA", manifest=SAMPLE_MANIFEST)
    store, cache, _wsc = _store(config, settings, metadata_store)
    cache.set_pod(
        env_id,
        LivePod(phase="Pending", ready=False, waiting_reason="CreateContainerConfigError"),
    )

    env = store.get(env_id)
    assert env.status == EnvStatus.error
    # Issue-only (qa_log Q6, CT-08): the rider mirrors the failed-phase precedent and stays
    # silent — `_curated_status_reason` is gated on the pending statuses, and this env is `error`.
    assert env.status_reason is None
    errors = [i for i in env.issues if i.severity == IssueSeverity.error]
    assert len(errors) == 1
    assert errors[0].time is None  # live re-derived, so no timestamp (CT-20)
    assert errors[0].title == store_module._WEDGED_POD_TITLE
    assert errors[0].detail == store_module._WEDGED_POD_DETAILS["CreateContainerConfigError"]
    assert "CreateContainerConfigError" not in errors[0].detail  # curated, never the raw token
    assert "start the environment again" in errors[0].detail  # …and the remedy is named


def test_an_unschedulable_pod_explains_itself(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # The pod-level half of the wedge (an unschedulable pod names no waiting container):
    # `LivePod.unschedulable` drives the same branch through the same predicate, with its own
    # curated prose.
    env_id = "e-wedged-unsched"
    write_env(metadata_store, env_id, "pvginkel/DA", manifest=SAMPLE_MANIFEST)
    store, cache, _wsc = _store(config, settings, metadata_store)
    cache.set_pod(env_id, LivePod(phase="Pending", ready=False, unschedulable=True))

    env = store.get(env_id)
    assert env.status == EnvStatus.error
    assert env.status_reason is None
    errors = [i for i in env.issues if i.severity == IssueSeverity.error]
    assert len(errors) == 1
    assert errors[0].detail == store_module._WEDGED_POD_DETAILS[live_module.UNSCHEDULABLE_REASON]
    assert "Unschedulable" not in errors[0].detail


def test_a_wedged_pod_does_not_double_up_with_a_stored_error(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # Same guarantee the failed-phase entry has: `derive_status` short-circuits on the recorded
    # error BEFORE it reads the pod, so family 1 carries the explanation and the wedge entry
    # stands down (`not meta.has_error`).
    env_id = "e-wedged-and-recorded"
    write_env(metadata_store, env_id, "pvginkel/DA", manifest=SAMPLE_MANIFEST)
    metadata_store.append_issue(
        env_id,
        EnvIssue(severity=IssueSeverity.error, title="Bring-up failed", detail="clone failed"),
    )
    store, cache, _wsc = _store(config, settings, metadata_store)
    cache.set_pod(
        env_id, LivePod(phase="Pending", ready=False, waiting_reason="CreateContainerConfigError")
    )

    env = store.get(env_id)
    assert env.status == EnvStatus.error
    assert [i.title for i in env.issues if i.severity == IssueSeverity.error] == ["Bring-up failed"]
    assert env.status_reason == "clone failed"  # the recorded error's detail still wins the rider


def test_a_stuck_pull_stays_starting_with_its_rider(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # CT-08 (qa_log Q3): `ImagePullBackOff` is EXCLUDED from the terminal set — a stuck pull can
    # self-heal, so it keeps `starting` + the "Image pull failed: …" rider and files NO error.
    env_id = "e-stuck-pull"
    write_env(metadata_store, env_id, "pvginkel/DA", op=EnvOp.start, manifest=SAMPLE_MANIFEST)
    store, cache, _wsc = _store(config, settings, metadata_store)
    cache.set_pod(
        env_id,
        LivePod(
            phase="Pending",
            ready=False,
            waiting_reason="ImagePullBackOff",
            waiting_image="ghcr.io/x/img:1",
        ),
    )

    env = store.get(env_id)
    assert env.status == EnvStatus.starting
    assert env.status_reason == "Image pull failed: ghcr.io/x/img:1"
    assert env.issues == []


def test_the_terminal_set_has_one_definition_with_full_prose_coverage() -> None:
    # No drift (slice 110): both readers resolve through the ONE predicate in live.py (next to
    # FAILED_PHASES, same rationale) …
    assert status_module.wedged_reason is live_module.wedged_reason
    assert store_module.wedged_reason is live_module.wedged_reason
    # … and the prose map covers exactly the reasons the predicate can return, so a reason cannot
    # join the terminal set without its operator-facing explanation (KeyError otherwise).
    assert set(store_module._WEDGED_POD_DETAILS) == (
        live_module.TERMINAL_WAITING_REASONS | {live_module.UNSCHEDULABLE_REASON}
    )
    # The raw k8s token never appears in the prose the operator reads (CT-02).
    for token, detail in store_module._WEDGED_POD_DETAILS.items():
        assert token not in store_module._WEDGED_POD_TITLE
        assert token not in detail


def _looping_pod(**overrides: Any) -> LivePod:
    """A pod that is up and crash-looping: Running, never Ready, the counted signal at the line."""
    fields: dict[str, Any] = {
        "phase": "Running",
        "ready": False,
        "restart_count": live_module.CRASH_LOOP_RESTART_THRESHOLD,
        "crash_loop_restarts": live_module.CRASH_LOOP_RESTART_THRESHOLD,
        "restart_reason": "CrashLoopBackOff",
        "waiting_reason": "CrashLoopBackOff",
        # This deployment's stamp, so a read taken once the pod recovers is not also carrying the
        # stale-worker warning (which is gated on `running`).
        "deployment_id": SAMPLE_DEPLOYMENT_ID,
    }
    return LivePod(**{**fields, **overrides})


def test_a_crash_looping_pod_explains_itself(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # The error producer's CRASH-LOOP branch (slice 142, #531): this env used to derive `starting`,
    # ride the reassuring "Starting pod" rider and project `issues == []` — a diagnosis on no
    # surface at all. It now derives `error` (status.py) and this entry explains it, so CT-11 holds
    # for the third live shape too.
    env_id = "e-crash-loop"
    write_env(metadata_store, env_id, "pvginkel/DA", op=EnvOp.start, manifest=SAMPLE_MANIFEST)
    store, cache, _wsc = _store(config, settings, metadata_store)
    cache.set_pod(env_id, _looping_pod())

    env = store.get(env_id)
    assert env.status == EnvStatus.error
    # The reassuring rider goes with the pending status it was gated on (_SETUP_PENDING_STATUSES).
    assert env.status_reason is None
    errors = [i for i in env.issues if i.severity == IssueSeverity.error]
    assert len(errors) == 1
    assert errors[0].time is None  # live re-derived, so no timestamp (CT-20)
    assert errors[0].title == store_module._CRASH_LOOP_TITLE
    assert errors[0].detail == store_module._CRASH_LOOP_DETAILS[live_module.CrashLoop.never_ready]
    assert "start the environment again" in errors[0].detail  # the remedy is named
    # NOT the corpse's prose: "will not come back on its own" is false of a pod that is restarting.
    assert errors[0].detail != store_module._FAILED_POD_DETAIL


def test_a_crash_looping_sidecar_gets_the_same_diagnosis(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # A crash-looping SERVICE SIDECAR is the same shape — up, never Ready, undiagnosed — and it
    # contributes nothing to `restart_count` (main containers only). The new counted signal is what
    # reaches it, and the wire field keeps its meaning: `pod.restartCount` still reads 0 here.
    env_id = "e-crash-loop-sidecar"
    write_env(metadata_store, env_id, "pvginkel/DA", op=EnvOp.start, manifest=SAMPLE_MANIFEST)
    store, cache, _wsc = _store(config, settings, metadata_store)
    cache.set_pod(env_id, _looping_pod(restart_count=0, restart_reason=None))

    env = store.get(env_id)
    assert env.status == EnvStatus.error
    assert env.pod is not None and env.pod.restart_count == 0
    assert [i.title for i in env.issues] == [store_module._CRASH_LOOP_TITLE]


def test_a_recovered_pod_keeps_nothing_of_the_crash_loop(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # Live-derived, never stored (the #349 sticky-entry constraint): the SAME env, read once while
    # looping and again once its pod is Ready, keeps no trace of the diagnosis — no entry, no
    # status_reason, and nothing written to metadata.json for the next read to pick up.
    env_id = "e-crash-loop-recovered"
    write_env(metadata_store, env_id, "pvginkel/DA", op=EnvOp.start, manifest=SAMPLE_MANIFEST)
    store, cache, _wsc = _store(config, settings, metadata_store)
    cache.set_pod(env_id, _looping_pod())
    assert store.get(env_id).status == EnvStatus.error

    cache.set_pod(env_id, _looping_pod(ready=True, waiting_reason=None))
    env = store.get(env_id)
    assert env.status == EnvStatus.running
    assert env.issues == []
    assert env.status_reason is None
    assert metadata_store.read(env_id).issues == []


def test_a_crash_looping_pod_does_not_double_up_with_a_stored_error(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # Same guarantee the other two live shapes have: `derive_status` short-circuits on the recorded
    # error before it reads the pod, so family 1 carries the explanation and this entry stands down.
    env_id = "e-crash-loop-and-recorded"
    write_env(metadata_store, env_id, "pvginkel/DA", op=EnvOp.start, manifest=SAMPLE_MANIFEST)
    metadata_store.append_issue(
        env_id,
        EnvIssue(severity=IssueSeverity.error, title="Bring-up failed", detail="clone failed"),
    )
    store, cache, _wsc = _store(config, settings, metadata_store)
    cache.set_pod(env_id, _looping_pod())

    env = store.get(env_id)
    assert env.status == EnvStatus.error
    assert [i.title for i in env.issues if i.severity == IssueSeverity.error] == ["Bring-up failed"]


def test_a_pod_below_the_crash_loop_line_keeps_its_bring_up_rider(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # The complement of the diagnosis, at the projection: a bring-up that has stumbled once is
    # still coming up, so it keeps `starting` + the "Starting pod" rider and files NO error — the
    # tightness the predicate exists for, seen from the surfaces the operator reads.
    env_id = "e-one-restart"
    write_env(metadata_store, env_id, "pvginkel/DA", op=EnvOp.start, manifest=SAMPLE_MANIFEST)
    store, cache, _wsc = _store(config, settings, metadata_store)
    cache.set_pod(env_id, _looping_pod(restart_count=1, crash_loop_restarts=1))

    env = store.get(env_id)
    assert env.status == EnvStatus.starting
    assert env.status_reason == store_module._STARTING_POD_PHRASE
    assert env.issues == []


def test_the_crash_loop_has_one_definition_and_curated_prose() -> None:
    # No drift, exactly as the wedge: both readers resolve through the ONE predicate in live.py …
    assert status_module.crash_loop_kind is live_module.crash_loop_kind
    assert store_module.crash_loop_kind is live_module.crash_loop_kind
    # … the prose map covers exactly the halves the predicate can return, so neither surface can
    # pick a half the other cannot explain (KeyError otherwise) …
    assert set(store_module._CRASH_LOOP_DETAILS) == set(live_module.CrashLoop)
    # … and the raw k8s token never reaches the card (the wedge details' contract), nor does any
    # restart count: `events._detail_for` compares this prose to decide whether to re-render the
    # operator's card, so a value that moves per read would re-render it on every crash.
    assert "CrashLoopBackOff" not in store_module._CRASH_LOOP_TITLE
    for detail in store_module._CRASH_LOOP_DETAILS.values():
        assert "CrashLoopBackOff" not in detail
        assert not any(char.isdigit() for char in detail)


# --- slice 184: the pod that WAS Ready and is now looping down (#551) --------------------
#
# The other half of the same question. Such a pod carries the diagnosis nowhere in its snapshot —
# k8s keeps only a container's last run — so the projection subtracts the durable last-Ready
# watermark off the env's record, and everything else about the entry is the half above's.

_SERVED_POD_UID = "8c1f4d2e-0000-4a11-9b3c-000000000551"


def _served_looping_pod(**overrides: Any) -> LivePod:
    """A pod that has SERVED and is now up and not Ready, its one container at 7 restarts.

    `crash_loop_restarts` is 0 for it BY CONSTRUCTION (`live._crash_loop_restarts` reads the pod's
    conditions and declines a pod that has been Ready), which is exactly why the watermark exists:
    without one this pod is the undiagnosed env the slice is about."""
    fields: dict[str, Any] = {
        "phase": "Running",
        "ready": False,
        "restart_count": 7,
        "crash_loop_restarts": 0,
        "container_restarts": frozenset({("dev", 7)}),
        "uid": _SERVED_POD_UID,
        "restart_reason": "CrashLoopBackOff",
        "waiting_reason": "CrashLoopBackOff",
        # This deployment's stamp, so a read taken once the pod recovers carries no stale-worker
        # warning (which is gated on `running`).
        "deployment_id": SAMPLE_DEPLOYMENT_ID,
    }
    return LivePod(**{**fields, **overrides})


def _stamp_watermark(
    metadata_store: MetadataStore,
    env_id: str,
    restarts: dict[str, int],
    *,
    pod_uid: str = _SERVED_POD_UID,
) -> None:
    """Where the env's containers stood the last time its pod was observed Ready — written
    directly, because what is on trial here is the READER (`ready_watermark.py` owns the write)."""
    meta = metadata_store.read(env_id)
    assert meta is not None
    watermark = ReadyWatermark(pod_uid=pod_uid, restarts=restarts)
    metadata_store.write(meta.model_copy(update={"restarts_at_last_ready": watermark}))


def test_a_pod_that_served_and_is_now_looping_down_explains_itself(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # R1's outcome, on the fault path the operator actually meets: an env that came up, went down
    # and is looping used to derive `starting`, ride the reassuring "Starting pod" rider and project
    # `issues == []`. It now derives `error` and says what is wrong in the operator's terms.
    env_id = "e-looping-down"
    write_env(metadata_store, env_id, "pvginkel/DA", op=EnvOp.start, manifest=SAMPLE_MANIFEST)
    _stamp_watermark(metadata_store, env_id, {"dev": 4})
    store, cache, _wsc = _store(config, settings, metadata_store)
    cache.set_pod(env_id, _served_looping_pod())

    env = store.get(env_id)
    assert env.status == EnvStatus.error
    assert env.status_reason is None  # the rider goes with the pending status it is gated on
    errors = [i for i in env.issues if i.severity == IssueSeverity.error]
    assert len(errors) == 1
    assert errors[0].time is None  # live re-derived, so no timestamp (CT-20)
    assert errors[0].title == store_module._CRASH_LOOP_TITLE
    assert errors[0].detail == store_module._CRASH_LOOP_DETAILS[live_module.CrashLoop.was_ready]
    assert "start the environment again" in errors[0].detail  # the remedy is named
    # NOT the never-Ready half's prose: "never becomes ready" is false of a pod that served.
    assert errors[0].detail != store_module._CRASH_LOOP_DETAILS[live_module.CrashLoop.never_ready]
    # Nothing about the diagnosis is stored — the watermark is the only durable half.
    assert metadata_store.read(env_id).issues == []


def test_a_pod_that_served_keeps_its_bring_up_reading_below_the_line(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # The same tightness the never-Ready half has, at the surfaces the operator reads: two restarts
    # since the last Ready is a stumble, so the env keeps `starting`, its rider and an empty
    # channel. `error` fans out as a loud `environment.error` push, and this env must not fire one.
    env_id = "e-looping-down-below"
    write_env(metadata_store, env_id, "pvginkel/DA", op=EnvOp.start, manifest=SAMPLE_MANIFEST)
    _stamp_watermark(metadata_store, env_id, {"dev": 5})
    store, cache, _wsc = _store(config, settings, metadata_store)
    cache.set_pod(env_id, _served_looping_pod())  # 7 now, 5 then → two since

    env = store.get(env_id)
    assert env.status == EnvStatus.starting
    assert env.status_reason == store_module._STARTING_POD_PHRASE
    assert env.issues == []


def test_the_was_ready_diagnosis_is_gone_the_read_after_the_pod_is_ready(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # The #349 sticky-entry constraint, on the half whose INPUT is durable: the same env read while
    # looping and again once its pod is Ready keeps no trace of the diagnosis. The record's
    # watermark is stale for that second read (`ready_watermark.py` re-stamps it), and the entry is
    # gone anyway — a Ready pod is never looping, whatever the delta says.
    env_id = "e-looping-down-recovered"
    write_env(metadata_store, env_id, "pvginkel/DA", op=EnvOp.start, manifest=SAMPLE_MANIFEST)
    _stamp_watermark(metadata_store, env_id, {"dev": 4})
    store, cache, _wsc = _store(config, settings, metadata_store)
    cache.set_pod(env_id, _served_looping_pod())
    assert store.get(env_id).status == EnvStatus.error

    cache.set_pod(env_id, _served_looping_pod(ready=True, waiting_reason=None))
    env = store.get(env_id)
    assert env.status == EnvStatus.running
    assert env.issues == []
    assert env.status_reason is None
    assert metadata_store.read(env_id).issues == []


def test_a_watermark_left_over_from_a_replaced_pod_diagnoses_nothing(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # Nothing clears the field when a pod is replaced — an op change is not a pod change — so a
    # record naming the PREVIOUS pod is the ordinary case on the `/stop` → `/start` path, and the
    # replacement's counters start again at zero. Subtracting one from the other would invent a
    # loop out of the old pod's history; the live pod is read exactly as it is today instead.
    env_id = "e-replaced-pod"
    write_env(metadata_store, env_id, "pvginkel/DA", op=EnvOp.start, manifest=SAMPLE_MANIFEST)
    _stamp_watermark(metadata_store, env_id, {"dev": 0}, pod_uid="the-pod-before")
    store, cache, _wsc = _store(config, settings, metadata_store)
    cache.set_pod(env_id, _served_looping_pod())

    env = store.get(env_id)
    assert env.status == EnvStatus.starting
    assert env.issues == []
    # An env carrying NO watermark at all — never observed Ready, or running since before the
    # field existed — reads the same way: absence is not evidence.
    _stamp_watermark(metadata_store, env_id, {"dev": 0})
    assert store.get(env_id).status == EnvStatus.error
    meta = metadata_store.read(env_id)
    metadata_store.write(meta.model_copy(update={"restarts_at_last_ready": None}))
    assert store.get(env_id).status == EnvStatus.starting


def test_the_projection_keeps_a_stopped_envs_error_entry(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # THE INVARIANT IS ONE-DIRECTIONAL, and this is its ONLY guard. `status == error` implies
    # an error entry; the converse is deliberately NOT required. `derive_status` reads the op before
    # `errored`, so a `stopped` env carrying a stored error derives `stopped` WHILE KEEPING the
    # entry. "Completing" the invariant into a symmetric one would need a status-dependent filter:
    # MORE code, and it would swallow an entry the projection did not write and cannot date.
    # Asserting the status alone would pass on that bug, so assert the ENTRY.
    #
    # The metadata is written directly because what is on trial is the PROJECTION, not the
    # lifecycle: the service's own stop/kill drop the error entries (clear rule 4) before the store
    # ever sees them.
    env_id = "e-killed-with-error"
    write_env(metadata_store, env_id, "pvginkel/DA", op=EnvOp.stop, manifest=SAMPLE_MANIFEST)
    metadata_store.append_issue(
        env_id,
        EnvIssue(
            severity=IssueSeverity.error,
            title="Bring-up failed",
            detail="the explanation the operator keeps",
        ),
    )
    store, _cache, _wsc = _store(config, settings, metadata_store)

    env = store.get(env_id)
    assert env.status == EnvStatus.stopped  # the op wins — the entry does not hold it in `error`…
    assert [(i.severity, i.title) for i in env.issues] == [
        (IssueSeverity.error, "Bring-up failed")
    ]  # …and the entry reaches the card rather than being filtered out under that status


def test_errors_precede_warnings_in_the_channel(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # CT-34: the operator reads the fatal thing first. The stored list is appended warning-FIRST so
    # a projection that merely concatenated its sources would fail this — and within a severity the
    # order is source order, so the card cannot reshuffle between reads on identical state.
    env_id = "proj-c7d8e9"
    write_env(metadata_store, env_id, "netide/Repo", manifest=_manifest_sharing_thing())
    _leave_shadowed_copy(metadata_store, env_id)
    for issue in (
        EnvIssue(severity=IssueSeverity.warning, title="stored warning"),
        EnvIssue(severity=IssueSeverity.error, title="stored error"),
    ):
        metadata_store.append_issue(env_id, issue)
    store, cache, _wsc = _store(config, settings, metadata_store)
    cache.set_pod(
        env_id,
        LivePod(phase="Running", ready=True, deployment_id=SAMPLE_DEPLOYMENT_ID),
    )

    issues = store.get(env_id).issues
    severities = [i.severity for i in issues]
    assert severities == sorted(severities, key=lambda s: s != IssueSeverity.error)
    assert issues[0].title == "stored error"
    # Within the warnings: stored first, then the live producers in a fixed derivation order.
    assert [i.title for i in issues[1:]] == [
        "stored warning",
        "Leftover repository copies",
    ]
    assert store.get(env_id).issues == issues  # stable across reads on identical state


def test_a_clean_env_projects_an_empty_channel(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # CT-01: `issues` is ALWAYS PRESENT — `[]`, never null and never absent — including on an env
    # with no pod and nothing stored. Asserted on the serialized body too, since "present but
    # empty" is a wire property a Python-side `== []` cannot tell apart from "absent".
    env_id = "e-clean-channel"
    write_env(metadata_store, env_id, "pvginkel/DA", manifest=SAMPLE_MANIFEST)
    store, _cache, _wsc = _store(config, settings, metadata_store)

    env = store.get(env_id)
    assert env.issues == []
    assert env.cleanup_pending is False
    body = json.loads(env.model_dump_json(by_alias=True))
    assert body["issues"] == []
    assert body["cleanupPending"] is False


# A manifest that read_manifest parses to a mapping but pydantic rejects (`extra=forbid` trips on
# the unknown key), so `_load_manifest` hits `ManifestInvalid` rather than `ManifestNotFound` — the
# present-but-invalid case, distinct from an absent (default) manifest (cf. test_manifest_reader).
_INVALID_MANIFEST: dict[str, Any] = {"bogus": 1}


def _manifest_warning(env: Any) -> EnvIssue | None:
    return next((i for i in env.issues if i.title == store_module._BROKEN_MANIFEST_TITLE), None)


def test_a_running_env_with_an_invalid_manifest_warns(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # T3 (slice 110): a running env whose on-disk `.kubecoder/config.yaml` is present but invalid is
    # projected degraded — services/ports empty, ref None, exactly as an absent manifest — and NOW a
    # warning names it instead of only a log line. Live (`time=None`), and it never touches
    # `derive_status`: the pod is ready, so the env stays `running`.
    env_id = "e-broken-manifest"
    write_env(metadata_store, env_id, "pvginkel/DA", manifest=_INVALID_MANIFEST)
    store, cache, _wsc = _store(config, settings, metadata_store)
    cache.set_pod(
        env_id,
        LivePod(
            phase="Running", ready=True, node_name="srvk8s4", deployment_id=SAMPLE_DEPLOYMENT_ID
        ),
    )

    env = store.get(env_id)
    assert env.status == EnvStatus.running
    # The degrade is unchanged — this task only adds the explaining warning.
    assert env.services == []
    assert env.ports == []
    assert env.ref is None

    warnings = [i for i in env.issues if i.severity == IssueSeverity.warning]
    assert [i.title for i in warnings] == [store_module._BROKEN_MANIFEST_TITLE]  # exactly one
    warning = warnings[0]
    assert warning.severity == IssueSeverity.warning  # not `error`: the pod is running
    assert warning.time is None  # live re-derived, so no timestamp
    assert warning.detail == store_module._BROKEN_MANIFEST_DETAIL
    assert "running with no services or ports" in warning.detail  # the prose the gate makes true
    assert ".kubecoder/config.yaml" in warning.detail  # names the file to fix


def test_a_running_env_without_a_manifest_carries_no_manifest_warning(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # The D060 default case: an ABSENT manifest degrades the env identically but is a supported
    # quiet state, so `_load_manifest` returns `(None, False)` and NO manifest warning is filed —
    # the invalid-vs-absent distinction the task exists to carry.
    env_id = "e-no-manifest-running"
    write_env(metadata_store, env_id, "pvginkel/DA")  # no manifest on disk
    store, cache, _wsc = _store(config, settings, metadata_store)
    cache.set_pod(env_id, LivePod(phase="Running", ready=True, node_name="srvk8s4"))

    env = store.get(env_id)
    assert env.status == EnvStatus.running
    assert _manifest_warning(env) is None


def test_a_running_env_with_a_valid_manifest_carries_no_manifest_warning(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # The happy path: a well-formed manifest is not invalid, so `manifest_invalid` is False and the
    # producer stays silent even though the env is running.
    env_id = "e-valid-manifest-running"
    write_env(metadata_store, env_id, "pvginkel/DA", manifest=SAMPLE_MANIFEST)
    store, cache, _wsc = _store(config, settings, metadata_store)
    cache.set_pod(env_id, LivePod(phase="Running", ready=True, node_name="srvk8s4"))

    env = store.get(env_id)
    assert env.status == EnvStatus.running
    assert _manifest_warning(env) is None


def test_a_stopped_env_with_an_invalid_manifest_carries_no_manifest_warning(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # THE RUNNING-GATE (T3 boundary). `work/` survives a stop (D099), so a stopped env's on-disk
    # manifest can be invalid and `_load_manifest` still hits `ManifestInvalid` — but the env has no
    # pod, so it derives `stopped`, and "it is running with no services or ports" would be a lie.
    # `_load_manifest` is pod-state-agnostic, so the gate is the projection's job — no warning here.
    env_id = "e-broken-manifest-stopped"
    write_env(metadata_store, env_id, "pvginkel/DA", op=EnvOp.stop, manifest=_INVALID_MANIFEST)
    store, _cache, _wsc = _store(config, settings, metadata_store)

    env = store.get(env_id)
    assert env.status == EnvStatus.stopped  # no pod ⇒ stopped, not running
    assert _manifest_warning(env) is None


def test_the_manifest_warning_sits_after_stored_warnings(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # Ordering: no error precedes it (a running env files none), and within the warnings it holds a
    # deterministic slot — stored warnings first (append order), then the live producers in their
    # fixed derivation order (its slot among those is pinned by the stale-worker test below).
    # Identical state re-reads identically, so the card never reshuffles. A stored WARNING keeps
    # `has_error` False, so the env still derives `running` and the gate holds.
    env_id = "e-broken-manifest-order"
    write_env(metadata_store, env_id, "pvginkel/DA", manifest=_INVALID_MANIFEST)
    metadata_store.append_issue(
        env_id, EnvIssue(severity=IssueSeverity.warning, title="stored warning")
    )
    store, cache, _wsc = _store(config, settings, metadata_store)
    cache.set_pod(
        env_id,
        LivePod(phase="Running", ready=True, deployment_id=SAMPLE_DEPLOYMENT_ID),
    )

    env = store.get(env_id)
    assert env.status == EnvStatus.running
    assert [i.title for i in env.issues] == [
        "stored warning",
        store_module._BROKEN_MANIFEST_TITLE,
    ]
    assert store.get(env_id).issues == env.issues  # stable across reads on identical state


# --- the image-builder gap warning (slice 159, R2) --------------------------------------
# `imageBuilder: true` is half a switch — the deployment's `kaniko` block is the other half. A
# manifest that asks for a builder the deployment cannot provide composes none, all five builder
# sites skipping silently, and this entry is the only thing that names the gap — on the DEPLOYMENT
# side, never sending the dev back to a manifest key they already set.
_BUILDER_MANIFEST: dict[str, Any] = {**SAMPLE_MANIFEST, "imageBuilder": True}


def _builder_gap_warning(env: Any) -> EnvIssue | None:
    return next(
        (i for i in env.issues if i.title == store_module._IMAGE_BUILDER_UNAVAILABLE_TITLE),
        None,
    )


def test_an_env_asking_for_a_builder_this_deployment_lacks_warns(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # The `config` fixture carries no `kaniko` block, so this env is exactly the R2 population: its
    # manifest opted in and the deployment cannot supply one. `warning`, never `error` — the env
    # starts, runs and serves with only its builder missing — and live, so it stores nothing and
    # `has_error` stays False (the status is untouched).
    env_id = "e-builder-gap"
    write_env(metadata_store, env_id, "pvginkel/DA", manifest=_BUILDER_MANIFEST)
    store, cache, _wsc = _store(config, settings, metadata_store)
    cache.set_pod(
        env_id,
        LivePod(
            phase="Running", ready=True, node_name="srvk8s4", deployment_id=SAMPLE_DEPLOYMENT_ID
        ),
    )

    env = store.get(env_id)
    assert env.status == EnvStatus.running
    assert not metadata_store.read(env_id).has_error
    assert [i.title for i in env.issues] == [store_module._IMAGE_BUILDER_UNAVAILABLE_TITLE]
    warning = env.issues[0]
    assert warning.severity == IssueSeverity.warning
    assert warning.time is None  # live re-derived, so no timestamp
    assert warning.detail == store_module._IMAGE_BUILDER_UNAVAILABLE_DETAIL
    # The prose the requirement exists for: the DEPLOYMENT is named as the half that cannot
    # provide a builder, and the dev is not sent to a manifest key they already set.
    assert "deployment" in warning.detail
    assert "Fix .kubecoder/config.yaml" not in warning.detail
    assert store.get(env_id).issues == env.issues  # stable across reads on identical state


def test_a_deployment_with_an_image_builder_files_no_gap_warning(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # The other half of the switch present ⇒ the env composes the builder it asked for and there is
    # nothing to report. Same record as the test above, read through a config that carries the
    # block: the entry is derived from the deployment config on every read, so a deployment that
    # regains it clears the entry with no stored state to reconcile.
    env_id = "e-builder-present"
    write_env(metadata_store, env_id, "pvginkel/DA", manifest=_BUILDER_MANIFEST)
    builder_config = ControllerConfig.model_validate(
        {**SAMPLE_CONFIG, "kaniko": IMAGE_BUILDER_CONFIG_BLOCK}
    )

    without_builder, cache, _wsc = _store(config, settings, metadata_store)
    cache.set_pod(env_id, LivePod(phase="Running", ready=True, node_name="srvk8s4"))
    assert _builder_gap_warning(without_builder.get(env_id)) is not None

    with_builder = make_store(builder_config, settings, metadata_store, cache, WorkerStatusCache())
    assert _builder_gap_warning(with_builder.get(env_id)) is None


def test_an_env_asking_for_no_builder_files_no_gap_warning(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # The default population, on the same builderless deployment: a manifest that never set the key
    # gets no builder by design, which is not a fault and files nothing.
    env_id = "e-no-builder-asked"
    write_env(metadata_store, env_id, "pvginkel/DA", manifest=SAMPLE_MANIFEST)
    store, cache, _wsc = _store(config, settings, metadata_store)
    cache.set_pod(env_id, LivePod(phase="Running", ready=True, node_name="srvk8s4"))

    assert _builder_gap_warning(store.get(env_id)) is None


def test_a_stopped_env_still_carries_the_image_builder_gap_warning(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # NO status gate, unlike the two pod-derived warnings above: the fault is a property of the
    # manifest (which survives a stop, D099) and of the deployment, and the entry's prose claims
    # nothing about a pod — so a stopped env still owes the operator the reason its next start
    # composes no builder.
    env_id = "e-builder-gap-stopped"
    write_env(metadata_store, env_id, "pvginkel/DA", op=EnvOp.stop, manifest=_BUILDER_MANIFEST)
    store, _cache, _wsc = _store(config, settings, metadata_store)

    env = store.get(env_id)
    assert env.status == EnvStatus.stopped
    assert _builder_gap_warning(env) is not None


# --- the fleetAdmin gap warning (slice 213, D199) --------------------------------------
# `capabilities.fleetAdmin: true` is half a switch — the adapter endpoint and bearer reference this
# controller's deployment was handed is the other half. A manifest asking for fleet reach the
# deployment cannot provide composes none, and this entry is the only thing that names the gap — on
# the DEPLOYMENT side, never sending the dev back to a manifest key they already set. The `settings`
# fixture carries no adapter, so it IS the "cannot provide" deployment.
_FLEET_MANIFEST: dict[str, Any] = {
    **SAMPLE_MANIFEST,
    "capabilities": {**SAMPLE_MANIFEST["capabilities"], "fleetAdmin": True},
}
_FLEET_ADAPTER = FleetAdapter(
    url="http://kubecoder-mcp:8080/mcp", secret_name="kubecoder-mcp-auth-token"
)


def _fleet_gap_warning(env: Any) -> EnvIssue | None:
    return next(
        (i for i in env.issues if i.title == store_module._FLEET_ADMIN_UNAVAILABLE_TITLE),
        None,
    )


def test_an_env_asking_for_fleet_reach_this_deployment_lacks_warns(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # `warning`, never `error` — the env starts, runs and serves with only its fleet reach missing,
    # which is D199's shape and never D208's refusal — and live, so it stores nothing and
    # `has_error` stays False.
    env_id = "e-fleet-gap"
    write_env(metadata_store, env_id, "pvginkel/DA", manifest=_FLEET_MANIFEST)
    store, cache, _wsc = _store(config, settings, metadata_store)
    cache.set_pod(
        env_id,
        LivePod(
            phase="Running", ready=True, node_name="srvk8s4", deployment_id=SAMPLE_DEPLOYMENT_ID
        ),
    )

    env = store.get(env_id)
    assert env.status == EnvStatus.running
    assert not metadata_store.read(env_id).has_error
    assert [i.title for i in env.issues] == [store_module._FLEET_ADMIN_UNAVAILABLE_TITLE]
    warning = env.issues[0]
    assert warning.severity == IssueSeverity.warning
    assert warning.time is None  # live re-derived, so no timestamp
    assert warning.detail == store_module._FLEET_ADMIN_UNAVAILABLE_DETAIL
    # The prose the ruling exists for: the DEPLOYMENT is named as the half that cannot provide, and
    # the dev is not sent to a manifest key they already set.
    assert "deployment" in warning.detail
    assert "Fix .kubecoder/config.yaml" not in warning.detail
    assert store.get(env_id).issues == env.issues  # stable across reads on identical state


def test_a_deployment_with_an_adapter_files_no_fleet_gap_warning(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # The other half of the switch present ⇒ the env gets the fleet reach it asked for and there is
    # nothing to report. Same record, read through settings that carry the adapter: the entry is
    # derived on every read, so a deployment that gains the values clears it with no stored state.
    env_id = "e-fleet-present"
    write_env(metadata_store, env_id, "pvginkel/DA", manifest=_FLEET_MANIFEST)
    store, cache, _wsc = _store(config, settings, metadata_store)
    cache.set_pod(env_id, LivePod(phase="Running", ready=True, node_name="srvk8s4"))
    assert _fleet_gap_warning(store.get(env_id)) is not None

    provided = make_store(
        config,
        replace(settings, fleet_adapter=_FLEET_ADAPTER),
        metadata_store,
        cache,
        WorkerStatusCache(),
    )
    assert _fleet_gap_warning(provided.get(env_id)) is None


def test_an_env_asking_for_no_fleet_reach_files_no_gap_warning(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # The default population, on the same adapterless deployment: a manifest that never set the key
    # gets no fleet reach by design, which is not a fault and files nothing.
    env_id = "e-no-fleet-asked"
    write_env(metadata_store, env_id, "pvginkel/DA", manifest=SAMPLE_MANIFEST)
    store, cache, _wsc = _store(config, settings, metadata_store)
    cache.set_pod(env_id, LivePod(phase="Running", ready=True, node_name="srvk8s4"))

    assert _fleet_gap_warning(store.get(env_id)) is None


def test_a_stopped_env_still_carries_the_fleet_gap_warning(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # NO status gate, for the image-builder gap's reason: the fault is a property of the manifest
    # (which survives a stop, D099) and of the deployment, and the entry claims nothing about a pod.
    env_id = "e-fleet-gap-stopped"
    write_env(metadata_store, env_id, "pvginkel/DA", op=EnvOp.stop, manifest=_FLEET_MANIFEST)
    store, _cache, _wsc = _store(config, settings, metadata_store)

    env = store.get(env_id)
    assert env.status == EnvStatus.stopped
    assert _fleet_gap_warning(env) is not None


# --- the fleetAdmin capability on the snapshot (slice 213) -----------------------------
# The positive form of the gap above, from the same two halves — so the leaf and the warning are
# mutually exclusive by construction, and `GET /environments/{envId}` reports the RESOLVED fact
# rather than the manifest key.


def test_fleet_reach_is_reported_only_when_both_halves_hold(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # One env record read through the two deployments: the ask alone buys nothing, and the pair is
    # what the snapshot reports. The warning is the exact complement on both reads.
    env_id = "e-fleet-leaf"
    write_env(metadata_store, env_id, "pvginkel/DA", manifest=_FLEET_MANIFEST)
    store, cache, _wsc = _store(config, settings, metadata_store)
    cache.set_pod(env_id, LivePod(phase="Running", ready=True, node_name="srvk8s4"))

    lacking = store.get(env_id)
    assert lacking.capabilities.fleet_admin.enabled is False
    assert _fleet_gap_warning(lacking) is not None

    provided = make_store(
        config,
        replace(settings, fleet_adapter=_FLEET_ADAPTER),
        metadata_store,
        cache,
        WorkerStatusCache(),
    ).get(env_id)
    assert provided.capabilities.fleet_admin.enabled is True
    assert _fleet_gap_warning(provided) is None
    # On the wire, beside the other capabilities rather than as a bare bool.
    assert provided.model_dump(by_alias=True)["capabilities"]["fleetAdmin"] == {"enabled": True}


def test_an_env_that_never_asked_reports_no_fleet_reach(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # Off by default, and a deployment that CAN provide does not grant it to an env that did not
    # ask — the ruling's whole point ("I don't want to give all environments access"). Both silent
    # shapes: the key absent, and the key explicitly false.
    store, cache, _wsc = _store(
        config, replace(settings, fleet_adapter=_FLEET_ADAPTER), metadata_store
    )
    for env_id, manifest in (
        ("e-fleet-silent", SAMPLE_MANIFEST),
        (
            "e-fleet-false",
            {
                **SAMPLE_MANIFEST,
                "capabilities": {**SAMPLE_MANIFEST["capabilities"], "fleetAdmin": False},
            },
        ),
    ):
        write_env(metadata_store, env_id, "pvginkel/DA", manifest=manifest)
        cache.set_pod(env_id, LivePod(phase="Running", ready=True, node_name="srvk8s4"))
        env = store.get(env_id)
        assert env.capabilities.fleet_admin.enabled is False
        assert _fleet_gap_warning(env) is None


def test_a_manifest_less_env_reports_no_fleet_reach(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # `github.level`'s footing beside it (D045): recovery, a `config.yaml` deleted after compose
    # and one gone invalid after compose all read false, because nothing records the grant the
    # running pod was composed with. Read on a deployment that CAN provide, so what is asserted is
    # the manifest-less rule and not the missing half.
    store, cache, _wsc = _store(
        config, replace(settings, fleet_adapter=_FLEET_ADAPTER), metadata_store
    )
    _write_recovery_env(metadata_store, "e-fleet-recovery", manifest=_FLEET_MANIFEST)
    write_env(metadata_store, "e-fleet-deleted", "pvginkel/DA")  # no config.yaml on disk
    write_env(metadata_store, "e-fleet-broken", "pvginkel/DA", manifest=_INVALID_MANIFEST)

    for env_id in ("e-fleet-recovery", "e-fleet-deleted", "e-fleet-broken"):
        cache.set_pod(env_id, LivePod(phase="Running", ready=True, node_name="srvk8s4"))
        assert store.get(env_id).capabilities.fleet_admin.enabled is False


# --- the capacityExempt capability on the snapshot (slice 246) -------------------------
# The repository's own word, resolved at read time off the env's current on-disk manifest — Pilot
# reads it off the environment resource to learn which envs it must never stop (R12).

_EXEMPT_MANIFEST: dict[str, Any] = {
    **SAMPLE_MANIFEST,
    "capabilities": {**SAMPLE_MANIFEST["capabilities"], "capacityExempt": True},
}


def test_an_exempt_manifest_reads_exempt_on_the_resource_and_the_list(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    env_id = "e-exempt"
    write_env(metadata_store, env_id, "pvginkel/DA", manifest=_EXEMPT_MANIFEST)
    write_env(metadata_store, "e-counted", "pvginkel/DB", manifest=SAMPLE_MANIFEST)
    store, cache, _wsc = _store(config, settings, metadata_store)
    cache.set_pod(env_id, LivePod(phase="Running", ready=True, node_name="srvk8s4"))

    env = store.get(env_id)
    assert env.capabilities.capacity_exempt.enabled is True
    # On the wire beside fleetAdmin, on fleetAdmin's shape.
    assert env.model_dump(by_alias=True)["capabilities"]["capacityExempt"] == {"enabled": True}
    listed = {e.env_id: e.capabilities.capacity_exempt.enabled for e in store.list().items}
    assert listed == {env_id: True, "e-counted": False}


def test_the_exemption_follows_the_current_manifest(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # Read time, not compose time: a running env whose config.yaml gains or loses the key reads
    # the key as it stands now — an explicit false included.
    env_id = "e-exempt-edited"
    store, cache, _wsc = _store(config, settings, metadata_store)
    write_env(metadata_store, env_id, "pvginkel/DA", manifest=SAMPLE_MANIFEST)
    cache.set_pod(env_id, LivePod(phase="Running", ready=True, node_name="srvk8s4"))
    assert store.get(env_id).capabilities.capacity_exempt.enabled is False

    write_env(metadata_store, env_id, "pvginkel/DA", manifest=_EXEMPT_MANIFEST)
    assert store.get(env_id).capabilities.capacity_exempt.enabled is True

    explicit_false = {
        **SAMPLE_MANIFEST,
        "capabilities": {**SAMPLE_MANIFEST["capabilities"], "capacityExempt": False},
    }
    write_env(metadata_store, env_id, "pvginkel/DA", manifest=explicit_false)
    assert store.get(env_id).capabilities.capacity_exempt.enabled is False


def test_a_manifest_less_env_is_not_exempt(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # R9: "the file must be there to be exempt" — recovery (whose file is never read), an absent
    # config.yaml and an invalid one all read false.
    store, cache, _wsc = _store(config, settings, metadata_store)
    _write_recovery_env(metadata_store, "e-exempt-recovery", manifest=_EXEMPT_MANIFEST)
    write_env(metadata_store, "e-exempt-absent", "pvginkel/DA")
    write_env(metadata_store, "e-exempt-broken", "pvginkel/DA", manifest=_INVALID_MANIFEST)

    for env_id in ("e-exempt-recovery", "e-exempt-absent", "e-exempt-broken"):
        cache.set_pod(env_id, LivePod(phase="Running", ready=True, node_name="srvk8s4"))
        assert store.get(env_id).capabilities.capacity_exempt.enabled is False


# --- recovery mode (slice 151, D205) ---------------------------------------------------
# An env whose own `.kubecoder/config.yaml` the controller REFUSED runs the constant floor instead
# of not at all, and its DECLARED mode — written by the bring-up that composed the floor — is what
# the projection reads to say so. The file itself answers nothing: a manifest refused by a
# validator or by `compose` parses perfectly on the read.
_REFUSAL = "manifest failed validation: tools[0].name: 'dev' is reserved"


def _recovery_error(env: Any) -> EnvIssue | None:
    return next((i for i in env.issues if i.title == store_module._RECOVERY_MODE_TITLE), None)


def _write_recovery_env(metadata_store: MetadataStore, env_id: str, **kwargs: Any) -> None:
    write_env(metadata_store, env_id, "pvginkel/DA", **kwargs)
    metadata_store.set_mode(env_id, EnvMode.recovery, _REFUSAL)


def test_a_recovery_env_errors_and_names_the_refusal(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # The projection half. The entry is an `error` — what the operator declared is not running —
    # carrying the refusal verbatim, and it is LIVE: `has_error` stays False, so the env derives
    # `running` rather than `error` and the pod is not disowned by its own card.
    env_id = "e-recovery"
    _write_recovery_env(metadata_store, env_id, manifest=SAMPLE_MANIFEST)
    store, cache, _wsc = _store(config, settings, metadata_store)
    cache.set_pod(
        env_id,
        LivePod(
            phase="Running", ready=True, node_name="srvk8s4", deployment_id=SAMPLE_DEPLOYMENT_ID
        ),
    )

    env = store.get(env_id)
    assert env.status == EnvStatus.running
    assert env.mode is EnvMode.recovery  # …and the mode is on the wire beside it
    assert not metadata_store.read(env_id).has_error
    error = _recovery_error(env)
    assert error is not None
    assert error.severity == IssueSeverity.error
    assert error.time is None  # live re-derived, so no timestamp
    assert _REFUSAL in error.detail  # the message itself, not a fixed prose stand-in
    # The remedy names the file AND the catalog and asserts neither is wrong (slice 158, R7): one
    # refusal joins five checks, and the fifth is a miss in the catalog rather than in the file.
    assert ".kubecoder/config.yaml" in error.detail
    assert "catalog" in error.detail
    # SAMPLE_MANIFEST parses perfectly and declares a ref, services and ports — NONE of which the
    # pod was built from, so the card describes the floor it actually has.
    assert env.services == []
    assert env.ports == []
    assert env.ref is None


def test_a_stopped_recovery_env_is_still_in_recovery(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # THE DURABILITY, projected. Unlike the live warnings this entry takes no `running` gate: the
    # mode is stored state, so an env with no pod at all is still in recovery and still owes the
    # operator the reason — which is why the prose claims no running pod. Pinned whole rather than
    # keyword-checked: only the full sentence shows whether it still reads true for a STOPPED env,
    # and a keyword check passes over the drift that matters ("runs" vs "running").
    env_id = "e-recovery-stopped"
    _write_recovery_env(metadata_store, env_id, op=EnvOp.stop, manifest=SAMPLE_MANIFEST)
    store, _cache, _wsc = _store(config, settings, metadata_store)

    env = store.get(env_id)

    assert env.status == EnvStatus.stopped  # no pod
    assert env.mode is EnvMode.recovery
    assert [(i.severity, i.title) for i in env.issues] == [
        (IssueSeverity.error, store_module._RECOVERY_MODE_TITLE)
    ]
    assert _recovery_error(env).detail == (
        "KubeCoder refused this environment's configuration, so it is in recovery mode — a minimal "
        "pod with the repository checkout and none of its services, ports or tools: "
        f"{_REFUSAL}. Fix that in .kubecoder/config.yaml or in the catalog, then restart the "
        "environment (or stop and start it again) to leave recovery mode."
    )


def test_the_two_broken_manifest_populations_read_differently(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # The demarcation this rests on. Same broken file on disk, two populations: the RECOVERY env
    # gets the `error`, while the env composed from a good manifest that was broken afterwards is
    # running what it was composed from and keeps slice 110's `warning` (D165's demarcation
    # unchanged). Each gets exactly one entry — never both.
    store, cache, _wsc = _store(config, settings, metadata_store)
    for env_id in ("e-pop-recovery", "e-pop-broken-since"):
        write_env(metadata_store, env_id, "pvginkel/DA", manifest=_INVALID_MANIFEST)
        cache.set_pod(
            env_id,
            LivePod(phase="Running", ready=True, deployment_id=SAMPLE_DEPLOYMENT_ID),
        )
    metadata_store.set_mode("e-pop-recovery", EnvMode.recovery, _REFUSAL)

    recovery = store.get("e-pop-recovery")
    broken_since = store.get("e-pop-broken-since")

    assert [(i.severity, i.title) for i in recovery.issues] == [
        (IssueSeverity.error, store_module._RECOVERY_MODE_TITLE)
    ]
    assert [(i.severity, i.title) for i in broken_since.issues] == [
        (IssueSeverity.warning, store_module._BROKEN_MANIFEST_TITLE)
    ]
    assert broken_since.mode is EnvMode.normal


# --- what a RECOVERY env projects (slice 151, R6) --------------------------------------
# Both assertions below are consequences of the same seam: `_load_manifest` resolves a recovery
# env's manifest to None WITHOUT reading the file, and the projection then flattens on it. What
# that None must NOT do is misstate the pod — which is the constant floor, so `none` is the grant it
# holds and it mounts no shared repo at all.


@pytest.mark.parametrize("default_level", [GithubLevel.rw, GithubLevel.none])
def test_a_recovery_env_projects_no_github_grant(
    settings: Settings, metadata_store: MetadataStore, default_level: GithubLevel
) -> None:
    # R6's NAMED OUTCOME, asserted rather than argued: the projected grant is two-way, so a
    # recovery env is `none` — the level its floor pod was composed with — whatever the deployment
    # default says and whatever the never-applied file on disk declares. That is what makes #549's
    # over-report population (an operator raising `defaultManifest.github` under an already-running
    # recovery env and seeing the new level projected before that pod is recomposed) structurally
    # impossible rather than merely unlikely: nothing here reads deployment config.
    env_id = "e-recovery-grant"
    _write_recovery_env(
        metadata_store,
        env_id,
        manifest={**SAMPLE_MANIFEST, "capabilities": {"github": GithubLevel.rw.value}},
    )
    config = ControllerConfig.model_validate(
        {**SAMPLE_CONFIG, "defaultManifest": {"github": default_level.value}}
    )
    store, cache, _wsc = _store(config, settings, metadata_store)
    cache.set_pod(env_id, LivePod(phase="Running", ready=True, deployment_id=SAMPLE_DEPLOYMENT_ID))

    env = store.get(env_id)

    assert env.capabilities.github.level is GithubLevel.none
    # …and the rest of the recovery projection is untouched: the refused file projects nothing.
    assert env.services == [] and env.ports == [] and env.ref is None


def test_a_manifest_less_env_in_normal_mode_keeps_projecting_none(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # The ruling's confinement. The other two populations reaching the same flattening — a
    # `config.yaml` DELETED after compose, and one that went INVALID after compose — hold their
    # COMPOSE-TIME grant, which nothing records. `none` under-reports it; projecting the deployment
    # default here would claim a token a pod composed at `github: none` never received.
    assert config.default_manifest.github is GithubLevel.rw  # the default the fix must NOT reach
    write_env(metadata_store, "e-grant-deleted", "pvginkel/DA")  # no config.yaml on disk
    write_env(metadata_store, "e-grant-invalid", "pvginkel/DA", manifest=_INVALID_MANIFEST)
    store, cache, _wsc = _store(config, settings, metadata_store)

    for env_id in ("e-grant-deleted", "e-grant-invalid"):
        cache.set_pod(
            env_id, LivePod(phase="Running", ready=True, deployment_id=SAMPLE_DEPLOYMENT_ID)
        )
        assert store.get(env_id).capabilities.github.level is GithubLevel.none


def test_a_recovery_env_reports_no_shadowed_dead_weight(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # #536, as ruled. A recovery env's pod composes no shared-repo overmount at all, so the copy its
    # refused file declares `shared` is the live tree the agent sees at /work/libs/thing. Reporting
    # it would put the bot's Clean up button in front of that tree — and EP-01 re-detects through
    # the same detector, so the endpoint stops deleting it too. Only the recovery `error` rides; the
    # identical normal env still reports the copy
    # (`test_dead_weight_projects_a_warning_and_sets_cleanup_pending`, same fixtures).
    env_id = "proj-a1b2c3"
    write_env(metadata_store, env_id, "netide/Repo", manifest=_manifest_sharing_thing())
    _leave_shadowed_copy(metadata_store, env_id)
    metadata_store.set_mode(env_id, EnvMode.recovery, _REFUSAL)
    store, cache, _wsc = _store(config, settings, metadata_store)
    cache.set_pod(env_id, LivePod(phase="Running", ready=True, deployment_id=SAMPLE_DEPLOYMENT_ID))

    env = store.get(env_id)

    assert env.cleanup_pending is False
    assert [(i.severity, i.title) for i in env.issues] == [
        (IssueSeverity.error, store_module._RECOVERY_MODE_TITLE),
    ]
    assert env.services == [] and env.ports == [] and env.ref is None


# --- the stale-worker warning (slice 110, D156) ----------------------------------------
# A running env whose live pod was composed by a PREVIOUS deployment carries an outdated worker
# against a controller that has no backwards compatibility for it (upgrade-roll.md). The projection
# reads that skew live off the pod's `deployment_id` stamp and files a `warning` — never touching
# `derive_status`, so the env stays `running` — that self-clears when the pod is recreated under the
# current id. More robust than the roll's log-only give-up site: it catches ANY stale pod.
_STALE_DEPLOYMENT_ID = "2026-07-01 00:00:00Z"  # an OLDER deployment than the controller's own


def _stale_warning(env: Any) -> EnvIssue | None:
    return next((i for i in env.issues if i.title == store_module._STALE_WORKER_TITLE), None)


def test_a_running_env_on_a_stale_worker_warns(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    env_id = "e-stale-worker"
    write_env(metadata_store, env_id, "pvginkel/DA", manifest=SAMPLE_MANIFEST)
    store, cache, _wsc = _store(config, settings, metadata_store)
    cache.set_pod(
        env_id,
        LivePod(
            phase="Running", ready=True, node_name="srvk8s4", deployment_id=_STALE_DEPLOYMENT_ID
        ),
    )

    env = store.get(env_id)
    assert env.status == EnvStatus.running  # additive surfacing — the warning never derives status
    warnings = [i for i in env.issues if i.severity == IssueSeverity.warning]
    assert [i.title for i in warnings] == [store_module._STALE_WORKER_TITLE]  # exactly one
    warning = warnings[0]
    assert warning.severity == IssueSeverity.warning  # not `error`: the pod is running and serving
    assert warning.time is None  # live re-derived, so no timestamp (CT-20)
    assert warning.detail == store_module._STALE_WORKER_DETAIL
    assert "previous KubeCoder deployment" in warning.detail  # names the cause
    assert "Stop it and then start it again" in warning.detail  # …and the stop→start remedy


def test_a_running_env_on_the_current_worker_carries_no_stale_warning(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # The common case: the pod's stamp matches the controller's own id, so no warning is filed.
    env_id = "e-current-worker"
    write_env(metadata_store, env_id, "pvginkel/DA", manifest=SAMPLE_MANIFEST)
    store, cache, _wsc = _store(config, settings, metadata_store)
    cache.set_pod(
        env_id,
        LivePod(
            phase="Running", ready=True, node_name="srvk8s4", deployment_id=SAMPLE_DEPLOYMENT_ID
        ),
    )

    env = store.get(env_id)
    assert env.status == EnvStatus.running
    assert _stale_warning(env) is None


def test_an_unstamped_worker_is_treated_as_stale(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # The documented `None`-stamp choice (plan T3): a pod composed before the deployment-id stamp
    # existed carries no id, which is not the controller's id either — stale by the same rule
    # `upgrade_roll` applies to a missing stamp (it rolls it). `LivePod.deployment_id` is None here.
    env_id = "e-unstamped-worker"
    write_env(metadata_store, env_id, "pvginkel/DA", manifest=SAMPLE_MANIFEST)
    store, cache, _wsc = _store(config, settings, metadata_store)
    cache.set_pod(env_id, LivePod(phase="Running", ready=True, node_name="srvk8s4"))

    env = store.get(env_id)
    assert env.status == EnvStatus.running
    assert _stale_warning(env) is not None  # None ≠ the controller's id → stale


def test_a_stopped_env_carries_no_stale_worker_warning(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # A stopped env has no pod to compare, and the gate is `running` regardless — nothing to warn.
    env_id = "e-stale-stopped"
    write_env(metadata_store, env_id, "pvginkel/DA", op=EnvOp.stop, manifest=SAMPLE_MANIFEST)
    store, _cache, _wsc = _store(config, settings, metadata_store)

    env = store.get(env_id)
    assert env.status == EnvStatus.stopped
    assert _stale_warning(env) is None


def test_the_stale_worker_warning_holds_a_fixed_slot_among_the_live_warnings(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # Ordering (CT-34): the new producer preserves the invariant — it is a `warning`, so it sits in
    # the warning partition (after any error), and among the live warnings it holds a deterministic
    # slot: after the broken-manifest warning. Identical state re-reads identically. (No error can
    # accompany it: a recorded error derives `error`, and the gate is `running` — so "after any
    # error" is guaranteed by the partition, exercised elsewhere.)
    env_id = "e-stale-worker-order"
    write_env(metadata_store, env_id, "pvginkel/DA", manifest=_INVALID_MANIFEST)
    store, cache, _wsc = _store(config, settings, metadata_store)
    cache.set_pod(
        env_id,
        LivePod(phase="Running", ready=True, deployment_id=_STALE_DEPLOYMENT_ID),
    )

    env = store.get(env_id)
    assert env.status == EnvStatus.running
    assert [i.title for i in env.issues] == [
        store_module._BROKEN_MANIFEST_TITLE,
        store_module._STALE_WORKER_TITLE,
    ]
    assert store.get(env_id).issues == env.issues  # stable across reads on identical state


# --- the setup-failure warning (slice 155, #439) ---------------------------------------
# The advisory setup sequence reaches the wire on `Environment.setup`, a channel the VS Code
# extension never reads — its warning surface renders `env.issues`. So a failed step ALSO becomes a
# `warning` on that channel, assembled from the same blob the projection already holds: live, no
# timestamp, and gone with the worker-status entry. It derives no status — an advisory failure never
# gates readiness — and the bot card's ⚠️ header and issues section carrying it too is accepted.
_SETUP_FAILED_BLOB: dict[str, Any] = {
    "overall": "failed",
    "steps": [
        {"name": "apt-update", "command": "apt-get update", "status": "succeeded"},
        {
            "name": "setup-1",
            "command": "pip install -r requirements.txt",
            "status": "failed",
            "outputTail": "ERROR: Could not find a version that satisfies foo",
        },
    ],
}

_SETUP_SKIPPED_BLOB: dict[str, Any] = {
    "overall": "succeeded",
    "steps": [
        {"name": "apt-update", "command": "apt-get update", "status": "succeeded"},
        {"name": "apt-install", "command": "apt-get install -y", "status": "skipped"},
    ],
}


def _setup_warning(env: Any) -> EnvIssue | None:
    return next((i for i in env.issues if i.title == store_module._SETUP_FAILED_TITLE), None)


def _running_env_with_setup(
    config: ControllerConfig,
    settings: Settings,
    metadata_store: MetadataStore,
    env_id: str,
    setup: dict[str, Any] | None,
) -> tuple[EnvironmentStore, WorkerStatusCache]:
    """A running env with a worker-status entry carrying ``setup`` (``None`` → an entry with no
    setup blob at all), the shape every assertion below reads."""
    write_env(metadata_store, env_id, "pvginkel/DA", manifest=SAMPLE_MANIFEST)
    store, cache, wsc = _store(config, settings, metadata_store)
    seed_worker_status(wsc, env_id, setup=setup)
    cache.set_pod(
        env_id,
        LivePod(
            phase="Running", ready=True, node_name="srvk8s4", deployment_id=SAMPLE_DEPLOYMENT_ID
        ),
    )
    return store, wsc


def test_a_failed_setup_step_warns_on_the_issue_channel(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # The whole of R1's controller half: the failure that reaches `setup` today ALSO reaches the one
    # channel every consumer of the error/warning surface reads. `warning`, never `error` — the
    # sequence continues through failures and gates no readiness, so the env stays `running`.
    env_id = "e-setup-warn"
    store, _wsc = _running_env_with_setup(
        config, settings, metadata_store, env_id, _SETUP_FAILED_BLOB
    )

    env = store.get(env_id)
    assert env.status == EnvStatus.running  # additive surfacing — the warning derives no status
    warning = _setup_warning(env)
    assert warning is not None
    assert warning.severity == IssueSeverity.warning
    assert warning.time is None  # live re-derived, so no timestamp (CT-20)
    # Reading ONLY this entry, the operator learns that setup failed AND which step did: the
    # extension shows nothing else, so the prose is their whole route to the fact.
    assert warning.detail is not None
    assert "pip install -r requirements.txt" in warning.detail
    assert "apt-get update" not in warning.detail  # the succeeded step is not named
    assert ".kubecoder/config.yaml" in warning.detail  # …and where the fix goes
    # The setup blob it is assembled from is untouched — the two channels carry the same failure.
    assert env.setup is not None and env.setup.overall == SetupStepStatus.failed


def test_the_setup_warning_names_every_failed_step(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # More than one `setup:` command can fail — the sequence runs on through the first — so the
    # entry names them all rather than the first alone.
    env_id = "e-setup-warn-many"
    store, _wsc = _running_env_with_setup(
        config,
        settings,
        metadata_store,
        env_id,
        {
            "overall": "failed",
            "steps": [
                {"name": "setup-1", "command": "make deps", "status": "failed"},
                {"name": "setup-2", "command": "npm ci", "status": "succeeded"},
                {"name": "setup-3", "command": "./configure", "status": "failed"},
            ],
        },
    )

    warning = _setup_warning(store.get(env_id))
    assert warning is not None and warning.detail is not None
    assert "make deps" in warning.detail
    assert "./configure" in warning.detail
    assert "npm ci" not in warning.detail


def test_a_failed_walked_checkout_names_the_checkout_and_its_project_yaml(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # A checkout the worker set up at pod start fails in that checkout's project.yaml, not in
    # config.yaml: the entry names the checkout through the step's command and sends the fix to
    # whichever of the two files the failing command lives in.
    env_id = "e-setup-warn-walked"
    store, _wsc = _running_env_with_setup(
        config,
        settings,
        metadata_store,
        env_id,
        {
            "overall": "failed",
            "steps": [
                {
                    "name": "project-setup-Architecture",
                    "command": "cd /work/Architecture && kc project setup",
                    "status": "failed",
                },
            ],
        },
    )

    warning = _setup_warning(store.get(env_id))
    assert warning is not None
    assert warning.detail == (
        "These setup commands failed: cd /work/Architecture && kc project setup. Whatever they "
        "install or configure is missing from the environment. Fix the file the failing command "
        "lives in — .kubecoder/config.yaml, or that checkout's .kubecoder/project.yaml — then "
        "restart the environment to run setup again."
    )


def test_two_failed_walked_checkouts_are_two_distinct_entries(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    env_id = "e-setup-warn-walked-two"
    store, _wsc = _running_env_with_setup(
        config,
        settings,
        metadata_store,
        env_id,
        {
            "overall": "failed",
            "steps": [
                {
                    "name": "project-setup-Architecture",
                    "command": "cd /work/Architecture && kc project setup",
                    "status": "failed",
                },
                {
                    "name": "project-setup-HelmCharts",
                    "command": "cd /work/HelmCharts && kc project setup",
                    "status": "failed",
                },
            ],
        },
    )

    warning = _setup_warning(store.get(env_id))
    assert warning is not None and warning.detail is not None
    assert warning.detail.startswith(
        "These setup commands failed: cd /work/Architecture && kc project setup; "
        "cd /work/HelmCharts && kc project setup. "
    )


def test_a_failed_step_warns_while_later_steps_are_still_running(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # The sequence does not stop at a failure, so a blob can hold a failed step AND a running one.
    # The failure already happened, so the entry is filed then — not once every step has stopped.
    env_id = "e-setup-warn-inflight"
    store, _wsc = _running_env_with_setup(
        config,
        settings,
        metadata_store,
        env_id,
        {
            "overall": "failed",
            "steps": [
                {"name": "setup-1", "command": "make deps", "status": "failed"},
                {"name": "setup-2", "command": "npm ci", "status": "running"},
            ],
        },
    )

    warning = _setup_warning(store.get(env_id))
    assert warning is not None and warning.detail is not None
    assert "make deps" in warning.detail
    assert "npm ci" not in warning.detail  # a step still running has not failed


@pytest.mark.parametrize(
    ("case", "setup"),
    [
        ("running", _SETUP_RUNNING_BLOB),
        ("succeeded", _SETUP_BLOB),
        ("skipped", _SETUP_SKIPPED_BLOB),
        ("no blob", None),
    ],
)
def test_setup_that_has_not_failed_files_nothing(
    config: ControllerConfig,
    settings: Settings,
    metadata_store: MetadataStore,
    case: str,
    setup: dict[str, Any] | None,
) -> None:
    # No false positives: setup still in flight, setup that succeeded, a sequence whose only
    # non-succeeded step was SKIPPED (an empty `packages:` list), and an entry with no blob at all.
    env_id = f"e-setup-quiet-{case.replace(' ', '-')}"
    store, _wsc = _running_env_with_setup(config, settings, metadata_store, env_id, setup)

    env = store.get(env_id)
    assert env.issues == []


def test_an_env_with_no_worker_status_entry_carries_no_setup_warning(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # The entry's lifetime IS the cache entry's: a stopped env has none, projects no setup blob, and
    # so projects no warning either — nothing survives to claim a setup failure of a past pod.
    env_id = "e-setup-stopped"
    write_env(metadata_store, env_id, "pvginkel/DA", op=EnvOp.stop, manifest=SAMPLE_MANIFEST)
    store, _cache, _wsc = _store(config, settings, metadata_store)

    env = store.get(env_id)
    assert env.status == EnvStatus.stopped
    assert env.setup is None
    assert env.issues == []


def test_the_setup_warning_goes_when_the_cache_entry_does(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # Live, not stored: eviction (the env stopped, the stream dropped) clears the entry on the NEXT
    # READ, exactly as it clears the setup blob — nothing latched it.
    env_id = "e-setup-evicted"
    store, wsc = _running_env_with_setup(
        config, settings, metadata_store, env_id, _SETUP_FAILED_BLOB
    )
    assert _setup_warning(store.get(env_id)) is not None

    wsc.pop(env_id)

    env = store.get(env_id)
    assert env.setup is None
    assert _setup_warning(env) is None


def test_the_setup_warning_holds_a_fixed_slot_among_the_live_warnings(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # Ordering (CT-34): a `warning`, so it sits in the warning partition, and among the live
    # warnings it holds a deterministic slot — after the pod-derived ones, before dead weight.
    # Identical state re-reads identically, which is what keeps `events._detail_for` quiet. (The
    # broken-manifest warning cannot join them: dead weight is detected off the manifest, so an
    # invalid one yields no copies.)
    env_id = "e-setup-warn-order"
    write_env(metadata_store, env_id, "netide/Repo", manifest=_manifest_sharing_thing())
    _leave_shadowed_copy(metadata_store, env_id)
    store, cache, wsc = _store(config, settings, metadata_store)
    seed_worker_status(wsc, env_id, setup=_SETUP_FAILED_BLOB)
    cache.set_pod(env_id, LivePod(phase="Running", ready=True, deployment_id=_STALE_DEPLOYMENT_ID))

    env = store.get(env_id)
    assert [i.title for i in env.issues] == [
        store_module._STALE_WORKER_TITLE,
        store_module._SETUP_FAILED_TITLE,
        store_module._DEAD_WEIGHT_TITLE,
    ]
    assert store.get(env_id).issues == env.issues  # stable across reads on identical state


def test_a_stored_error_still_precedes_the_setup_warning(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # The partition needs nothing new for the producer: an error — here a recorded one, which also
    # derives the env's status — stays ahead of the setup warning the live half files.
    env_id = "e-setup-warn-after-error"
    write_env(metadata_store, env_id, "pvginkel/DA", manifest=SAMPLE_MANIFEST)
    metadata_store.append_issue(
        env_id,
        EnvIssue(severity=IssueSeverity.error, title="Bring-up failed", detail="image pull"),
    )
    store, _cache, wsc = _store(config, settings, metadata_store)
    seed_worker_status(wsc, env_id, setup=_SETUP_FAILED_BLOB)

    env = store.get(env_id)
    assert env.status == EnvStatus.error
    assert [i.severity for i in env.issues] == [IssueSeverity.error, IssueSeverity.warning]
    assert env.issues[1].title == store_module._SETUP_FAILED_TITLE


# --- the projection of a DIVERGENT on-disk manifest -------------------------------------
# The projection reads the ON-DISK file, which is never guaranteed to describe the running pod: the
# dev edits it mid-session, and a recovery env's file names by definition something the catalog does
# not hold. Slice 153 refuses such a config at the compose seams, and that changes nothing here —
# the projection still has to claim only what the environment is actually running.
#
# The default profile here is UNLIKE the fallback the projection used to fall through to in the
# field it feeds: 4Gi rather than the old
# ``DEFAULT_MEMORY_LIMIT`` "8Gi". Under SAMPLE_CONFIG's own 8Gi profile every assertion below
# passes on the pre-fix projection, which is exactly why the bug survived the suite.
_DIVERGENCE_CONFIG: dict[str, Any] = {
    **SAMPLE_CONFIG,
    "profiles": {
        "claude-dev": {
            "mainContainer": {
                "name": "dev",
                "image": "registry:5000/kube-coder-dev:latest",
                "resources": {"limits": {"memory": "4Gi"}},
            },
        }
    },
}


@pytest.mark.parametrize(
    ("authored", "expected"),
    [
        ("ghost-profile", "claude-dev"),  # unknown → the projection's own fallback
        ("", "claude-dev"),  # empty → asking for the default outright
        ("claude-dev", "claude-dev"),  # known → itself, untouched
    ],
)
def test_the_card_names_the_profile_the_env_is_composed_on(
    settings: Settings, metadata_store: MetadataStore, authored: str, expected: str
) -> None:
    # A `profile` the catalog does not hold is the on-disk state of every env slice 153 routes to
    # the recovery floor, and `EnvironmentBuilder.build` indexes `profiles[...]` with a deliberate
    # subscript — so the fallback is what keeps the card renderable at all for exactly that
    # population. It also decides what `/capacity` is handed: naming a profile the deployment does
    # not have would charge the env a memory limit belonging to no profile at all.
    env_id = "e-profile-projection"
    write_env(
        metadata_store, env_id, "pvginkel/DA", manifest={**SAMPLE_MANIFEST, "profile": authored}
    )
    store, cache, _wsc = _store(
        ControllerConfig.model_validate(_DIVERGENCE_CONFIG), settings, metadata_store
    )
    cache.set_pod(env_id, LivePod(phase="Running", ready=True, node_name="srvk8s4"))

    env = store.get(env_id)
    assert env is not None
    assert env.profile == expected
    # The fallback profile's OWN limit, not a constant standing in for it.
    assert env.memory_limit == "4Gi"


def test_a_dropped_service_is_not_projected_as_a_running_one(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # Slice 142 R1's live-container filter, at the projection seam (the service-level twin of the
    # profile fallback above). A `services` entry the running pod does not carry — a mid-edit file,
    # or a recovery env's own config — must not be listed: projecting it took `state` from pod
    # readiness and carried `expose` straight through from the selector, so a ready env's card
    # asserted that a service the pod never ran was ready and serving :9000.
    env_id = "e-service-projection"
    write_env(
        metadata_store,
        env_id,
        "pvginkel/DA",
        manifest={
            **SAMPLE_MANIFEST,
            "services": [{"use": "ghost-service", "expose": [9000]}, "postgres"],
        },
    )
    store, cache, _wsc = _store(config, settings, metadata_store)
    cache.set_pod(
        env_id,
        LivePod(
            phase="Running",
            ready=True,
            node_name="srvk8s4",
            container_names=frozenset({"postgres"}),
        ),
    )

    env = store.get(env_id)
    assert env is not None
    assert [s.name for s in env.services] == ["postgres"]
    # The surviving entry keeps its own projection — the filter is a skip, not a truncation.
    assert env.services[0].state == "ready"


# --- a service's last termination (slice 253) -------------------------------------------


def _env_with_service_terminations(
    config: ControllerConfig,
    settings: Settings,
    metadata_store: MetadataStore,
    env_id: str,
    terminations: dict[str, ContainerTermination],
    *,
    ready: bool = True,
) -> EnvironmentStore:
    """A running env composed with the sample manifest's two services, its pod carrying
    ``terminations`` as its sidecars' last terminations."""
    write_env(metadata_store, env_id, "pvginkel/DA", manifest=SAMPLE_MANIFEST)
    store, cache, _wsc = _store(config, settings, metadata_store)
    cache.set_pod(
        env_id,
        LivePod(
            phase="Running",
            ready=ready,
            node_name="srvk8s4",
            sidecar_terminations=frozenset(terminations.items()),
            container_names=frozenset({"postgres", "minio"}),
        ),
    )
    return store


def test_a_service_carries_its_containers_last_termination(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # R3: the pod's record of the service container's most recent termination rides the service
    # entry, field for field; a service whose container has not terminated carries null.
    finished = datetime(2026, 11, 12, 8, 15, 30, tzinfo=UTC)
    store = _env_with_service_terminations(
        config,
        settings,
        metadata_store,
        "e-service-oom",
        {"postgres": ContainerTermination("OOMKilled", 137, finished)},
    )

    env = store.get("e-service-oom")
    assert env is not None
    services = {s.name: s for s in env.services}
    killed = services["postgres"].last_termination
    assert killed is not None
    assert (killed.reason, killed.exit_code, killed.finished_at) == ("OOMKilled", 137, finished)
    assert services["minio"].last_termination is None

    wire = {s["name"]: s for s in env.model_dump(by_alias=True, mode="json")["services"]}
    assert wire["postgres"]["lastTermination"] == {
        "reason": "OOMKilled",
        "exitCode": 137,
        "finishedAt": "2026-11-12T08:15:30Z",
    }
    assert wire["minio"]["lastTermination"] is None


@pytest.mark.parametrize("ready", [True, False])
def test_a_service_termination_leaves_its_state_the_pods_readiness(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore, ready: bool
) -> None:
    # A killed service container restarts in place: `state` stays what the pod's readiness says,
    # and the termination is what tells the kill.
    store = _env_with_service_terminations(
        config,
        settings,
        metadata_store,
        "e-service-state",
        {"postgres": ContainerTermination("OOMKilled", 137, datetime(2026, 11, 12, tzinfo=UTC))},
        ready=ready,
    )

    env = store.get("e-service-state")
    assert env is not None
    assert {s.name: s.state for s in env.services} == dict.fromkeys(
        ("minio", "postgres"), "ready" if ready else "pending"
    )


def test_a_service_termination_the_pod_gives_no_detail_for_carries_nulls(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # What the pod's status leaves out stays null — no reason, exit code or time is made up.
    store = _env_with_service_terminations(
        config,
        settings,
        metadata_store,
        "e-service-bare",
        {"postgres": ContainerTermination(None, None, None)},
    )

    env = store.get("e-service-bare")
    assert env is not None
    wire = {s["name"]: s for s in env.model_dump(by_alias=True, mode="json")["services"]}
    assert wire["postgres"]["lastTermination"] == {
        "reason": None,
        "exitCode": None,
        "finishedAt": None,
    }


def test_a_service_termination_joins_on_the_catalog_containers_own_name(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # The pod keys a termination by CONTAINER name; the entry is listed under the catalog service's
    # name. A catalog container named otherwise than its service is read under its own name, and a
    # termination recorded under the service's name — another container's — is not this service's.
    cfg = ControllerConfig.model_validate(
        {
            **SAMPLE_CONFIG,
            "services": {
                **SAMPLE_CONFIG["services"],
                "edge": {
                    "container": {
                        "name": "edge-proxy",
                        "image": "registry:5000/edge:latest",
                        "resources": {"limits": {"memory": "256Mi"}},
                    },
                },
                "cache": {
                    "container": {
                        "name": "cache-server",
                        "image": "registry:5000/cache:latest",
                        "resources": {"limits": {"memory": "256Mi"}},
                    },
                },
            },
        }
    )
    env_id = "e-service-renamed"
    write_env(
        metadata_store,
        env_id,
        "pvginkel/DA",
        manifest={**SAMPLE_MANIFEST, "services": ["edge", "cache"]},
    )
    store, cache, _wsc = _store(cfg, settings, metadata_store)
    cache.set_pod(
        env_id,
        LivePod(
            phase="Running",
            ready=True,
            node_name="srvk8s4",
            sidecar_terminations=frozenset(
                {
                    ("edge-proxy", ContainerTermination("Error", 1, None)),
                    ("cache", ContainerTermination("OOMKilled", 137, None)),
                }
            ),
            container_names=frozenset({"edge-proxy", "cache-server", "cache"}),
        ),
    )

    env = store.get(env_id)
    assert env is not None
    services = {s.name: s for s in env.services}
    edge = services["edge"].last_termination
    assert edge is not None and (edge.reason, edge.exit_code) == ("Error", 1)
    assert services["cache"].last_termination is None


def test_a_service_of_an_env_with_no_pod_carries_no_termination(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    write_env(metadata_store, "e-service-stopped", "pvginkel/DA", manifest=SAMPLE_MANIFEST)
    store, _cache, _wsc = _store(config, settings, metadata_store)

    env = store.get("e-service-stopped")
    assert env is not None
    assert [s.name for s in env.services] == ["minio", "postgres"]
    assert [s.last_termination for s in env.services] == [None, None]


# --- one poison record among healthy envs (slice 063) -----------------------------------


def test_one_corrupt_record_does_not_break_the_list(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # The crash-loop this closes runs through `list`: the app lifespan awaits watch.start, whose
    # on_synced is the reconciler's baseline, which iterates store.list(). `list` reaches a record
    # through TWO paths and the dead-weight index build gets there FIRST (over every env id, before
    # any projection), so a guard at the projection alone would still take the whole list down.
    write_env(metadata_store, "e-good1", "pvginkel/A", manifest=SAMPLE_MANIFEST)
    write_env(metadata_store, "e-good2", "pvginkel/B", manifest=SAMPLE_MANIFEST)
    write_corrupt_env(metadata_store, "e-poison")
    store, cache, _wsc = _store(config, settings, metadata_store)
    cache.set_pod("e-good1", LivePod(phase="Running", ready=True, node_name="srvk8s4"))

    envs = {env.env_id: env for env in store.list().items}

    assert sorted(envs) == ["e-good1", "e-good2", "e-poison"]
    # The healthy envs project exactly as they would with no poison record on the share.
    assert envs["e-good1"].status == EnvStatus.running
    assert envs["e-good2"].status == EnvStatus.provisioning
    assert envs["e-good2"].repo == "pvginkel/B"


def test_a_corrupt_record_projects_as_a_loud_error_env(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # The degraded env is a REAL env, not a special case at each reader: it derives `error`, its
    # issue channel names the file the corrupt bytes were kept in, and that explanation is what
    # rides the card as the status reason.
    write_corrupt_env(metadata_store, "e-poison")
    store, _cache, _wsc = _store(config, settings, metadata_store)

    env = store.get("e-poison")

    assert env is not None
    assert env.status == EnvStatus.error
    assert [i.severity for i in env.issues] == [IssueSeverity.error]
    assert QUARANTINE_FILENAME in (env.issues[0].detail or "")
    assert env.status_reason == env.issues[0].detail
    # No sentinel identity is synthesized: an unsalvageable repo reads as unknown, and the profile
    # is the composed default every manifest-less env projects.
    assert env.repo == UNKNOWN_REPO


def test_the_session_set_comes_off_the_cache_entry_and_stays_off_the_projection(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # Slice 189: the set is read from the same worker-status cache entry the projection reads, and
    # is deliberately NOT a field on ``Environment`` — it moves on every Claude turn, and the
    # projection must not.
    env_id = "e-sessions"
    write_env(metadata_store, env_id, "pvginkel/DA", manifest=SAMPLE_MANIFEST)
    store, cache, wsc = _store(config, settings, metadata_store)
    cache.set_pod(env_id, LivePod(phase="Running", ready=True, node_name="srvk8s4"))
    seed_worker_status(
        wsc,
        env_id,
        sessions=[
            session_view("claude", title="Reviewing the chart"),
            session_view("batch-1", mode=SessionMode.headless),
        ],
    )

    assert [s.name for s in store.sessions(env_id)] == ["claude", "batch-1"]
    env = store.get(env_id)
    assert env is not None
    assert "sessions" not in env.model_dump(by_alias=True)


def test_an_env_with_no_cache_entry_and_no_registry_has_an_empty_session_set(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # A stopped or unreachable env holds no entry, so worker-derived detail is structurally absent
    # — and with no registry file on the share either, the set answers empty rather than raising.
    write_env(metadata_store, "e-nosessions", "pvginkel/DA", manifest=SAMPLE_MANIFEST)
    store, _cache, _wsc = _store(config, settings, metadata_store)

    assert store.sessions("e-nosessions") == []


def test_an_env_with_no_cache_entry_reports_the_workers_own_registry(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # Slice 217: the eviction that takes a stopped env's cache entry away is what makes the
    # worker's registry answer — so a stopped env reports the rows its next boot restores.
    env_id = "e-stopped"
    write_env(metadata_store, env_id, "pvginkel/DA", manifest=SAMPLE_MANIFEST, op=EnvOp.stop)
    write_session_registry(
        metadata_store,
        env_id,
        [session_entry("claude", title="Rolling the chart"), session_entry("claude-2")],
    )
    store, _cache, _wsc = _store(config, settings, metadata_store)

    assert [(s.name, s.title) for s in store.sessions(env_id)] == [
        ("claude", "Rolling the chart"),
        ("claude-2", "claude-2"),  # no stored title: the worker's own fallback to the name
    ]


def test_a_registry_row_projects_as_a_running_interactive_session(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # The view's ``state`` is live liveness and the registry's ``status`` is the restore
    # disambiguator — disjoint closed sets, so the projection maps one onto the other: BOTH
    # registry statuses read ``running``, because ``was-running`` means "ran when the pod went
    # down", i.e. exactly what comes back. ``stopped`` would read as dead. ``mode`` is
    # ``interactive`` by construction and ``sessionId`` stays unset (headless-only on the view).
    # ``working`` is false: an env with no live worker is running nothing.
    env_id = "e-projection"
    write_env(metadata_store, env_id, "pvginkel/DA", manifest=SAMPLE_MANIFEST, op=EnvOp.stop)
    stamp = datetime(2026, 9, 6, 4, 17, 1, tzinfo=UTC)
    write_session_registry(
        metadata_store,
        env_id,
        [
            session_entry("claude", status=SessionRegistryStatus.was_running, cwd="DA/docs"),
            session_entry("claude-2", last_activity_at=stamp),
        ],
    )
    store, _cache, _wsc = _store(config, settings, metadata_store)

    rows = store.sessions(env_id)

    assert [s.state for s in rows] == [SessionState.running, SessionState.running]
    assert [s.mode for s in rows] == [SessionMode.interactive, SessionMode.interactive]
    assert [s.cwd for s in rows] == ["DA/docs", "DA"]
    assert [s.session_id for s in rows] == [None, None]
    assert [s.working for s in rows] == [False, False]
    assert rows[1].last_activity_at == stamp


def test_a_stopped_envs_set_holds_no_headless_row_by_identity(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # R2, and the whole point of reading the registry rather than filtering a snapshot: the file
    # holds tmux rows ONLY — a headless session is an in-memory reservation the worker never
    # persists — so a stopped env cannot promise a headless row that would never come back. The
    # live set that DID carry one is gone with the cache entry.
    env_id = "e-headless-gone"
    write_env(metadata_store, env_id, "pvginkel/DA", manifest=SAMPLE_MANIFEST, op=EnvOp.stop)
    write_session_registry(metadata_store, env_id, [session_entry("claude")])
    store, _cache, _wsc = _store(config, settings, metadata_store)

    assert [(s.name, s.mode) for s in store.sessions(env_id)] == [
        ("claude", SessionMode.interactive)
    ]


def test_the_live_set_wins_over_the_registry(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # While the worker answers, its set is authoritative and the registry is not read at all —
    # the cache entry's presence is what decides, so a stale file can never shadow a live pull,
    # and the live set is the one that carries headless rows.
    env_id = "e-live-wins"
    write_env(metadata_store, env_id, "pvginkel/DA", manifest=SAMPLE_MANIFEST)
    write_session_registry(metadata_store, env_id, [session_entry("stale")])
    store, cache, wsc = _store(config, settings, metadata_store)
    cache.set_pod(env_id, LivePod(phase="Running", ready=True, node_name="srvk8s4"))
    seed_worker_status(
        wsc,
        env_id,
        sessions=[session_view("claude"), session_view("batch-1", mode=SessionMode.headless)],
    )

    assert [s.name for s in store.sessions(env_id)] == ["claude", "batch-1"]


def test_a_running_env_with_an_unreachable_worker_shows_no_headless_rows(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # The consequence the operator confirmed on 2026-09-07 as STATED BEHAVIOUR: an env that is
    # running but whose worker cannot answer holds no cache entry, so its list is the registry's
    # — tmux rows only — until that worker answers again.
    env_id = "e-unreachable"
    write_env(metadata_store, env_id, "pvginkel/DA", manifest=SAMPLE_MANIFEST)
    write_session_registry(metadata_store, env_id, [session_entry("claude")])
    store, cache, _wsc = _store(config, settings, metadata_store)
    cache.set_pod(env_id, LivePod(phase="Running", ready=True, node_name="srvk8s4"))

    assert [s.name for s in store.sessions(env_id)] == ["claude"]


def test_an_unknown_env_has_an_empty_session_set(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # No cache entry and no env folder at all (a deleted env a subscriber still asks about):
    # empty, not a raise.
    store, _cache, _wsc = _store(config, settings, metadata_store)

    assert store.sessions("pvginkel-da-gone") == []


# --- slice 201: the exposure DNS suffix -------------------------------------------------


def test_configured_dns_suffix_reaches_the_read_model(
    settings: Settings, metadata_store: MetadataStore
) -> None:
    # Both read-model names come from the deployment's ``exposure.dnsSuffix``: the env's own
    # ``dnsName`` (derived, no Service in the cache) and an offloaded port's https edge URL, which
    # still shares the naming helper the front-Service server-name uses (C2).
    config = ControllerConfig.model_validate(
        {
            **SAMPLE_CONFIG,
            "exposure": {**SAMPLE_CONFIG["exposure"], "dnsSuffix": "envs.example.test"},
        }
    )
    env_id = "e-suffix"
    manifest = {
        **SAMPLE_MANIFEST,
        "ports": [{"name": "web", "port": 5000, "type": "http", "sslOffload": True}],
        "services": [],
    }
    write_env(metadata_store, env_id, "pvginkel/DA", manifest=manifest)
    store, _cache, _wsc = _store(config, settings, metadata_store)

    env = store.get(env_id)
    assert env is not None
    assert env.endpoints.dns_name == f"{env_id}.envs.example.test"
    web = next(p for p in env.ports if p.name == "web")
    assert web.url == f"https://web.{env_id}.envs.example.test"


def test_read_model_dns_name_is_derived_not_read_back(
    settings: Settings, metadata_store: MetadataStore
) -> None:
    # Slice 201/R3: with a live Service in the cache the name is still minted from naming plus the
    # configured suffix — the Service contributes its LoadBalancer IP and nothing else, so a
    # running env and a provisioning one report the same name.
    config = ControllerConfig.model_validate(
        {**SAMPLE_CONFIG, "exposure": {"dnsSuffix": "envs.example.test"}}
    )
    env_id = "e-derived"
    write_env(metadata_store, env_id, "pvginkel/DA", manifest=SAMPLE_MANIFEST)
    store, cache, _wsc = _store(config, settings, metadata_store)
    cache.set_service(env_id, LiveService(load_balancer_ip="10.2.1.44"))

    env = store.get(env_id)
    assert env is not None
    assert env.endpoints.dns_name == f"{env_id}.envs.example.test"
    assert env.endpoints.load_balancer_ip == "10.2.1.44"


# --- what an env is reached at ----------------------------------------------------------


def _without_suffix(**overrides: Any) -> ControllerConfig:
    """SAMPLE_CONFIG with no DNS suffix, nor the annotations that need one."""
    return ControllerConfig.model_validate({**SAMPLE_CONFIG, "exposure": {}, **overrides})


def test_an_env_without_a_dns_name_is_reached_at_its_ipv4_address(
    settings: Settings, metadata_store: MetadataStore
) -> None:
    # The read model's host follows the live Service, so an address that comes or changes is there
    # on the next read. The name is null, and the first address is reported whatever its family.
    env_id = "e-address"
    write_env(metadata_store, env_id, "acme/widgets", manifest=SAMPLE_MANIFEST)
    store, cache, _wsc = _store(_without_suffix(), settings, metadata_store)

    def endpoints() -> Endpoints:
        env = store.get(env_id)
        assert env is not None
        return env.endpoints

    assert endpoints() == Endpoints(host=None, dns_name=None)

    cache.set_service(env_id, LiveService(load_balancer_ip="2001:db8::37"))
    assert endpoints() == Endpoints(host=None, dns_name=None, load_balancer_ip="2001:db8::37")

    for address in ("192.0.2.37", "192.0.2.38"):
        cache.set_service(env_id, LiveService(load_balancer_ip="2001:db8::37", ipv4=address))
        assert endpoints() == Endpoints(
            host=address, dns_name=None, load_balancer_ip="2001:db8::37"
        )


def test_the_ssh_link_is_offered_only_while_the_env_is_reached_at_a_host(
    settings: Settings, metadata_store: MetadataStore
) -> None:
    # A running sshd that nothing outside reaches has no link on the card; its state stands.
    env_id = "e-nohost"
    write_env(metadata_store, env_id, "acme/widgets", manifest=SAMPLE_MANIFEST)
    config = _without_suffix(sshd={"enabled": True, "authorizedKeys": ["ssh-ed25519 AAAA jdoe"]})
    store, cache, wsc = _store(config, settings, metadata_store)
    cache.set_pod(env_id, LivePod(phase="Running", ready=True, node_name="node-1"))
    seed_worker_status(wsc, env_id, sshd_state="running", sshd_opens="/work/DA")

    env = store.get(env_id)
    assert env is not None
    assert env.capabilities.sshd.state is SshdState.running
    assert env.capabilities.sshd.url is None

    cache.set_service(env_id, LiveService(load_balancer_ip="192.0.2.37", ipv4="192.0.2.37"))
    env = store.get(env_id)
    assert env is not None
    assert env.capabilities.sshd.url == OwnAddress(config).ssh_open_url(env_id)


def test_the_links_to_kubecoder_itself_follow_its_own_address(
    settings: Settings, metadata_store: MetadataStore
) -> None:
    # Without externalBaseUrl, the three redirects are at the address KubeCoder's Service has on
    # this read, and null while it has none. What they say of the env stands.
    env_id = "e-own"
    write_env(metadata_store, env_id, "acme/widgets", manifest=SAMPLE_MANIFEST)
    config = _without_suffix(
        externalBaseUrl="",
        headlampLogsUrl="https://headlamp.example.com/{env_id}",
        codeTunnel={"enabled": True},
        sshd={"enabled": True, "authorizedKeys": ["ssh-ed25519 AAAA jdoe"]},
    )
    own = OwnAddress(config, "kubecoder-external")
    store, cache, wsc = _store(config, settings, metadata_store, own)
    cache.set_pod(env_id, LivePod(phase="Running", ready=True, node_name="node-1"))
    cache.set_service(env_id, LiveService(load_balancer_ip="192.0.2.37", ipv4="192.0.2.37"))
    seed_worker_status(
        wsc,
        env_id,
        tunnel_state="active",
        tunnel_url="vscode://vscode-remote/tunnel+x/work",
        sshd_state="running",
        sshd_opens="/work/DA",
    )

    def links() -> list[str | None]:
        env = store.get(env_id)
        assert env is not None
        assert env.capabilities.code_tunnel.state is TunnelState.active
        assert env.capabilities.sshd.state is SshdState.running
        return [env.capabilities.code_tunnel.url, env.capabilities.sshd.url, env.logs_url]

    assert links() == [None] * 3
    for address in ("192.0.2.10", "192.0.2.11"):
        own.observe(address)
        assert links() == [
            f"http://{address}/environments/{env_id}/tunnel/open",
            f"http://{address}/environments/{env_id}/ssh/open",
            f"http://{address}/logs/{env_id}",
        ]


def test_without_a_suffix_every_link_is_at_the_address_the_env_has_now(
    settings: Settings, metadata_store: MetadataStore
) -> None:
    # No address, no link; an address that comes or changes moves every link on the next read. What
    # the program behind a port speaks decides the scheme: an `https` one keeps https, and so does
    # one that asks for HTTPS.
    env_id = "e-links"
    manifest = {
        **SAMPLE_MANIFEST,
        "ports": [
            {"name": "web", "port": 5000, "type": "http"},
            {"name": "app", "port": 5443, "type": "https"},
            {"name": "camera", "port": 5001, "type": "http", "sslOffload": True},
        ],
    }
    write_env(metadata_store, env_id, "acme/widgets", manifest=manifest)
    store, cache, _wsc = _store(_without_suffix(), settings, metadata_store)

    def links() -> list[str | None]:
        env = store.get(env_id)
        assert env is not None
        minio = next(s for s in env.services if s.name == "minio")
        return [p.url for p in env.ports] + [p.url for p in minio.exposed_ports]

    assert links() == [None] * 4
    for address in ("192.0.2.37", "192.0.2.38"):
        cache.set_service(env_id, LiveService(load_balancer_ip=address, ipv4=address))
        assert links() == [
            f"http://{address}:5000",
            f"https://{address}:5443",
            f"https://{address}:5001",
            f"http://{address}:9000",
        ]


def _no_address_warnings(env: Any) -> list[EnvIssue]:
    assert env is not None
    return [i for i in env.issues if i.title == store_module._NO_ADDRESS_TITLE]


@pytest.mark.parametrize(
    "service", [LiveService(), LiveService(load_balancer_ip="2001:db8::37")], ids=["none", "ipv6"]
)
def test_a_running_env_the_load_balancer_gave_no_ipv4_address_warns(
    settings: Settings, metadata_store: MetadataStore, service: LiveService
) -> None:
    # Only once it runs: the address of an env that is still starting may be on its way. The entry
    # goes by itself when the address is there.
    env_id = "e-noaddress"
    write_env(metadata_store, env_id, "acme/widgets", manifest=SAMPLE_MANIFEST)
    store, cache, _wsc = _store(_without_suffix(), settings, metadata_store)
    cache.set_service(env_id, service)
    assert _no_address_warnings(store.get(env_id)) == []

    cache.set_pod(env_id, LivePod(phase="Pending", ready=False, node_name="node-1"))
    assert _no_address_warnings(store.get(env_id)) == []

    cache.set_pod(env_id, LivePod(phase="Running", ready=True, node_name="node-1"))
    env = store.get(env_id)
    assert env is not None
    assert env.status is EnvStatus.running
    assert _no_address_warnings(env) == [
        EnvIssue(
            severity=IssueSeverity.warning,
            title=store_module._NO_ADDRESS_TITLE,
            detail=store_module._NO_ADDRESS_DETAIL,
        )
    ]

    cache.set_service(env_id, LiveService(load_balancer_ip="192.0.2.37", ipv4="192.0.2.37"))
    assert _no_address_warnings(store.get(env_id)) == []


def test_no_address_is_no_warning_with_a_suffix_or_without_a_service(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # A name is what the env is reached at, whatever its load balancer gave it, and an env that
    # publishes nothing has nothing to reach.
    env_id = "e-named"
    write_env(metadata_store, env_id, "acme/widgets", manifest=SAMPLE_MANIFEST)
    for deployment, service in ((config, LiveService()), (_without_suffix(), None)):
        store, cache, _wsc = _store(deployment, settings, metadata_store)
        cache.set_pod(env_id, LivePod(phase="Running", ready=True, node_name="node-1"))
        cache.set_service(env_id, service)
        assert _no_address_warnings(store.get(env_id)) == []


# --- the HTTPS warnings, of an env whose worker ends the HTTPS of its ports --------------


HTTPS_ENV = "e-https"
PRIVATE_ADDRESS = "192.168.1.20"
PUBLIC_ADDRESS = "203.0.113.7"


def _held(host: str, remaining: timedelta) -> HeldCertificate:
    return HeldCertificate(host=host, not_after=datetime.now(UTC) + remaining, root="3f9a1c2b")


def _https_env(
    settings: Settings,
    metadata_store: MetadataStore,
    *,
    exposure: dict[str, Any] | None = None,
    address: str | None = PRIVATE_ADDRESS,
    pod_age: timedelta = timedelta(minutes=30),
    held: HeldCertificate | None = None,
    **worker: Any,
) -> Environment:
    """A running env that is reached at ``address`` where ``exposure`` has no DNS suffix, whose pod
    started ``pod_age`` ago and whose worker holds the certificate ``held``, or waits for one."""
    write_env(metadata_store, HTTPS_ENV, "acme/widgets", manifest=SAMPLE_MANIFEST)
    config = ControllerConfig.model_validate({**SAMPLE_CONFIG, "exposure": exposure or {}})
    store, cache, wsc = _store(config, settings, metadata_store)
    started_at = datetime.now(UTC) - pod_age
    cache.set_pod(
        HTTPS_ENV, LivePod(phase="Running", ready=True, node_name="node-1", started_at=started_at)
    )
    cache.set_service(HTTPS_ENV, LiveService(load_balancer_ip=address, ipv4=address))
    state = "serving" if held is not None else "awaiting-certificate"
    seed_worker_status(
        wsc, HTTPS_ENV, **{"https_state": state, "https_certificate": held, **worker}
    )
    env = store.get(HTTPS_ENV)
    assert env is not None
    return env


def _https_warnings(env: Environment) -> list[str]:
    # These entries alone name HTTPS in their title. None of them holds the env back.
    issues = [i for i in env.issues if "HTTPS" in i.title]
    assert all(i.severity is IssueSeverity.warning and i.time is None for i in issues)
    assert env.status is EnvStatus.running
    return [i.title for i in issues]


@pytest.mark.parametrize("pod_age", [timedelta(seconds=5), timedelta(minutes=30)])
@pytest.mark.parametrize("held", [None, _held(PRIVATE_ADDRESS, timedelta(days=7))])
def test_an_address_that_is_not_private_warns_with_the_ways_to_have_https(
    settings: Settings,
    metadata_store: MetadataStore,
    pod_age: timedelta,
    held: HeldCertificate | None,
) -> None:
    # Whatever the worker holds still from an address before it, and with no grace: this one
    # doesn't go by itself.
    env = _https_env(settings, metadata_store, address=PUBLIC_ADDRESS, pod_age=pod_age, held=held)
    assert _https_warnings(env) == [store_module._HTTPS_PUBLIC_ADDRESS_TITLE]
    for way in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "DNS suffix", "sslOffload"):
        assert way in store_module._HTTPS_PUBLIC_ADDRESS_DETAIL


def test_a_dns_suffix_makes_the_address_no_matter(
    settings: Settings, metadata_store: MetadataStore
) -> None:
    env = _https_env(
        settings,
        metadata_store,
        exposure={"dnsSuffix": "envs.example.com"},
        address=PUBLIC_ADDRESS,
        held=_held(f"{HTTPS_ENV}.envs.example.com", timedelta(days=7)),
    )
    assert _https_warnings(env) == []


@pytest.mark.parametrize(
    "held",
    [
        None,
        _held(PRIVATE_ADDRESS, timedelta(minutes=-1)),
        _held("192.168.1.21", timedelta(days=7)),
    ],
    ids=["none", "ended", "for another address"],
)
def test_an_env_without_its_https_certificate_warns_past_the_grace(
    settings: Settings, metadata_store: MetadataStore, held: HeldCertificate | None
) -> None:
    fresh = _https_env(settings, metadata_store, pod_age=timedelta(seconds=90), held=held)
    assert _https_warnings(fresh) == []
    env = _https_env(settings, metadata_store, pod_age=timedelta(seconds=150), held=held)
    assert _https_warnings(env) == [store_module._HTTPS_NO_CERT_TITLE]
    assert "sslOffload" in store_module._HTTPS_NO_CERT_DETAIL


def test_an_https_certificate_warns_in_its_last_day_alone(
    settings: Settings, metadata_store: MetadataStore
) -> None:
    for remaining, expected in (
        (timedelta(days=7), []),
        (timedelta(hours=25), []),
        (timedelta(hours=23), [store_module._HTTPS_STALE_CERT_TITLE]),
    ):
        env = _https_env(settings, metadata_store, held=_held(PRIVATE_ADDRESS, remaining))
        assert _https_warnings(env) == expected


def test_an_env_that_has_no_https_of_kubecoders_carries_no_https_warning(
    settings: Settings, metadata_store: MetadataStore
) -> None:
    # One that is reached at nothing says that, and not these.
    nowhere = _https_env(settings, metadata_store, address=None)
    assert _https_warnings(nowhere) == []
    assert len(_no_address_warnings(nowhere)) == 1

    no_such_port = _https_env(
        settings, metadata_store, address=PUBLIC_ADDRESS, https_state="disabled"
    )
    assert _https_warnings(no_such_port) == []

    # A pod from before the HTTPS proxy was set up still has a worker that waits.
    proxy = _https_env(settings, metadata_store, exposure=SAMPLE_CONFIG["exposure"])
    assert _https_warnings(proxy) == []


# --- the tool-restart warning (slice 218, #894) -----------------------------------------
# A tool sidecar that restarts — an OOMKill is the plausible cause — comes back from its image, and
# the advisory setup sequence that apt-installed into it runs once per pod. So the setup product is
# gone while every other surface still reads healthy. Report only, on the one error/warning channel:
# the count is the whole signal (the crash-loop verdict needs a never-Ready pod plus three restarts,
# and never sees this), and the prose names the tools, and why each stopped where the pod says so
# (slice 253, KC-216), without carrying the count.
_TOOL_MANIFEST: dict[str, Any] = {
    **SAMPLE_MANIFEST,
    # Declared in an order that is neither the sorted one nor its reverse, so an assertion on the
    # joined names pins the `tools` declaration order rather than an incidental one.
    "tools": [
        {"use": "esp-idf"},
        {
            "name": "playwright",
            "image": "registry:5000/playwright:latest",
            "resources": {"limits": {"memory": "2Gi"}},
        },
        {"use": "arm-gcc"},
        {"use": "go"},
    ],
}


def _tool_restart_warning(env: Any) -> EnvIssue | None:
    return next((i for i in env.issues if i.title == store_module._TOOL_RESTARTED_TITLE), None)


def _env_with_restarts(
    config: ControllerConfig,
    settings: Settings,
    metadata_store: MetadataStore,
    env_id: str,
    restarts: dict[str, int],
    terminations: dict[str, ContainerTermination] | None = None,
    memory_limits: dict[str, str] | None = None,
) -> EnvironmentStore:
    """A running env declaring both tool shapes (a catalog selector and an inline tool), its pod
    carrying ``restarts`` as its per-container counters, ``terminations`` as its sidecars' last
    terminations and ``memory_limits`` as the limits its spec declares."""
    write_env(metadata_store, env_id, "pvginkel/DA", manifest=_TOOL_MANIFEST)
    store, cache, _wsc = _store(config, settings, metadata_store)
    cache.set_pod(
        env_id,
        LivePod(
            phase="Running",
            ready=True,
            node_name="srvk8s4",
            deployment_id=SAMPLE_DEPLOYMENT_ID,
            container_restarts=frozenset(restarts.items()),
            sidecar_terminations=frozenset((terminations or {}).items()),
            container_memory_limits=frozenset((memory_limits or {}).items()),
            container_names=frozenset(
                {"postgres", "minio", "esp-idf", "playwright", "arm-gcc", "go"}
            ),
        ),
    )
    return store


def _terminated(
    reason: str | None, exit_code: int | None, finished_at: datetime | None = None
) -> ContainerTermination:
    return ContainerTermination(reason=reason, exit_code=exit_code, finished_at=finished_at)


_OOM_KILLED = _terminated("OOMKilled", 137, datetime(2026, 11, 12, 8, 15, 30, tzinfo=UTC))
_TOOL_LOSS = (
    "A restarted tool container comes back from its image, without what setup installed into it."
)
_PLAIN_RESTART_REMEDY = "Restart the environment to run setup again."


def test_a_restarted_tool_sidecar_warns_naming_the_tools(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # The whole producer: both tool shapes are named from the manifest (a `use:` selector by its
    # `use`, an inline tool by its `name` — what the composer calls the container), and only the
    # tools are — the dev container's own restarts and a service sidecar's are somebody else's
    # subject, and a tool at 0 restarts has lost nothing.
    env_id = "e-tool-restart"
    store = _env_with_restarts(
        config,
        settings,
        metadata_store,
        env_id,
        {"dev": 2, "postgres": 3, "esp-idf": 1, "playwright": 4, "arm-gcc": 5, "go": 0},
        # A service's termination and a never-restarted tool's limit are on the pod too, and
        # neither reaches the prose.
        terminations={
            "postgres": _OOM_KILLED,
            "esp-idf": _terminated("Error", 1),
            "playwright": _terminated("Error", None),
            "arm-gcc": _terminated(None, 3),
        },
        memory_limits={"esp-idf": "2Gi", "go": "1Gi"},
    )

    env = store.get(env_id)
    assert env.status == EnvStatus.running  # additive surfacing — the warning derives no status
    warning = _tool_restart_warning(env)
    assert warning is not None
    assert warning.severity == IssueSeverity.warning  # the pod is up; every other container is fine
    assert warning.time is None  # live re-derived, so no timestamp (CT-20)
    # Exactly the restarted tools are named, in `tools` declaration order (which here is neither
    # the sorted order nor the pod's) — not `go` (a tool at 0 restarts), not the dev container and
    # not the `postgres` service sidecar. Each cause is the pod's own reason token and exit code,
    # whichever of the two it reports. Reading only this entry, the operator learns what was lost
    # and what puts it back: with no out-of-memory kill among them, that is still a plain restart.
    assert warning.detail == (
        "Restarted since the pod started: esp-idf (Error, exit code 1), "
        f"playwright (Error), arm-gcc (exit code 3). {_TOOL_LOSS} {_PLAIN_RESTART_REMEDY}"
    )


def test_a_restart_the_pod_reports_no_termination_for_names_no_cause(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # The counter moved and the pod says nothing about why — no termination at all, or one carrying
    # neither a reason nor an exit code. The warning says so; it never guesses a cause.
    env_id = "e-tool-no-cause"
    store = _env_with_restarts(
        config,
        settings,
        metadata_store,
        env_id,
        {"esp-idf": 1, "playwright": 1},
        terminations={"playwright": _terminated(None, None)},
        memory_limits={"esp-idf": "2Gi", "playwright": "2Gi"},
    )

    warning = _tool_restart_warning(store.get(env_id))
    assert warning is not None
    assert warning.detail == (
        "Restarted since the pod started: esp-idf (the pod reports no cause), "
        f"playwright (the pod reports no cause). {_TOOL_LOSS} {_PLAIN_RESTART_REMEDY}"
    )


def test_an_out_of_memory_kill_names_the_limit_and_the_key_that_raises_it(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # R2 (KC-216): a restart alone brings the tool back at the limit it just hit, so the entry
    # gives that limit and the key that raises it — on the `use:` entry for a catalog selector —
    # and restarting becomes the step that applies it, no longer the fix on offer.
    env_id = "e-tool-oom"
    store = _env_with_restarts(
        config,
        settings,
        metadata_store,
        env_id,
        {"esp-idf": 1},
        terminations={"esp-idf": _OOM_KILLED},
        memory_limits={"esp-idf": "2Gi", "playwright": "4Gi"},
    )

    warning = _tool_restart_warning(store.get(env_id))
    assert warning is not None
    assert warning.detail == (
        f"Restarted since the pod started: esp-idf (ran out of memory, limit 2Gi). {_TOOL_LOSS} "
        "Raise resources.limits.memory on its use: entry in .kubecoder/config.yaml, then restart "
        "the environment, which also runs setup again."
    )
    assert _PLAIN_RESTART_REMEDY not in warning.detail


def test_an_out_of_memory_kill_of_an_inline_tool_points_at_its_own_entry(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # An inline tool has no `use:` entry: its `resources` sits on its own entry under `tools:`.
    # A pod whose spec declares no limit for it gives none rather than inventing one.
    env_id = "e-tool-oom-inline"
    store = _env_with_restarts(
        config,
        settings,
        metadata_store,
        env_id,
        {"playwright": 1},
        terminations={"playwright": _OOM_KILLED},
    )

    warning = _tool_restart_warning(store.get(env_id))
    assert warning is not None
    assert warning.detail == (
        f"Restarted since the pod started: playwright (ran out of memory). {_TOOL_LOSS} Raise "
        "resources.limits.memory on its entry under tools: in .kubecoder/config.yaml, then "
        "restart the environment, which also runs setup again."
    )


def test_the_memory_remedy_is_aimed_at_the_tools_that_ran_out_of_memory(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # Several tools restarted and not all for the same reason: the instruction says which ones it
    # is about, and with an inline tool among them it names the place both shapes share.
    env_id = "e-tool-oom-mixed"
    store = _env_with_restarts(
        config,
        settings,
        metadata_store,
        env_id,
        {"esp-idf": 1, "playwright": 2, "arm-gcc": 1},
        terminations={
            "esp-idf": _OOM_KILLED,
            "playwright": _OOM_KILLED,
            "arm-gcc": _terminated("Error", 1),
        },
        memory_limits={"esp-idf": "2Gi", "playwright": "4Gi", "arm-gcc": "1Gi"},
    )

    warning = _tool_restart_warning(store.get(env_id))
    assert warning is not None
    assert warning.detail == (
        "Restarted since the pod started: esp-idf (ran out of memory, limit 2Gi), playwright "
        f"(ran out of memory, limit 4Gi), arm-gcc (Error, exit code 1). {_TOOL_LOSS} For each "
        "tool that ran out of memory, raise resources.limits.memory on its entry under tools: in "
        ".kubecoder/config.yaml, then restart the environment, which also runs setup again."
    )


def test_a_healthy_pod_and_a_pod_less_env_carry_no_tool_restart_warning(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # The common case, and the one either half of the read is missing: no counter above zero, and a
    # stopped env whose pod is gone (nothing to intersect the manifest's tool names with).
    healthy = _env_with_restarts(
        config, settings, metadata_store, "e-tool-healthy", {"dev": 0, "esp-idf": 0}
    )
    assert _tool_restart_warning(healthy.get("e-tool-healthy")) is None

    write_env(metadata_store, "e-tool-stopped", "pvginkel/DA", manifest=_TOOL_MANIFEST)
    stopped, _cache, _wsc = _store(config, settings, metadata_store)
    assert _tool_restart_warning(stopped.get("e-tool-stopped")) is None


def test_the_tool_restart_warning_carries_no_count_and_no_time(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # `events._detail_for` compares this assembled prose to decide whether to re-render the
    # operator's card, so an entry embedding the count, or when the tool last stopped, would push a
    # frame to every subscriber on every restart. One kill and nine read identically, whenever the
    # last one finished, and reading the same pod twice yields the same prose.
    once = _env_with_restarts(
        config,
        settings,
        metadata_store,
        "e-tool-once",
        {"esp-idf": 1},
        terminations={"esp-idf": _OOM_KILLED},
        memory_limits={"esp-idf": "2Gi"},
    )
    nine = _env_with_restarts(
        config,
        settings,
        metadata_store,
        "e-tool-nine",
        {"esp-idf": 9},
        terminations={
            "esp-idf": replace(_OOM_KILLED, finished_at=datetime(2026, 11, 12, 21, 4, tzinfo=UTC))
        },
        memory_limits={"esp-idf": "2Gi"},
    )

    first = _tool_restart_warning(once.get("e-tool-once"))
    later = _tool_restart_warning(nine.get("e-tool-nine"))
    assert first is not None and later is not None
    assert first.detail == later.detail
    assert _tool_restart_warning(once.get("e-tool-once")) == first
    # The only digits are the limit's: nothing counts restarts or dates one.
    assert first.detail is not None
    assert [char for char in first.detail if char.isdigit()] == ["2"]


def test_the_tool_restart_warning_moves_when_a_cause_changes(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # The other half of the re-render gate: the same tool, restarted for a different reason, is a
    # different entry, so the card does follow a cause that changed.
    killed = _env_with_restarts(
        config,
        settings,
        metadata_store,
        "e-tool-killed",
        {"esp-idf": 1},
        terminations={"esp-idf": _OOM_KILLED},
    )
    crashed = _env_with_restarts(
        config,
        settings,
        metadata_store,
        "e-tool-crashed",
        {"esp-idf": 2},
        terminations={"esp-idf": _terminated("Error", 1)},
    )

    first = _tool_restart_warning(killed.get("e-tool-killed"))
    later = _tool_restart_warning(crashed.get("e-tool-crashed"))
    assert first is not None and later is not None
    assert first.detail != later.detail


def test_the_tool_restart_warning_holds_a_fixed_slot_among_the_live_warnings(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # Ordering (CT-34): a `warning`, so it sits in the warning partition, and it holds a
    # deterministic slot — last of the pod-derived warnings, ahead of the setup failure.
    env_id = "e-tool-restart-order"
    write_env(metadata_store, env_id, "pvginkel/DA", manifest=_TOOL_MANIFEST)
    store, cache, wsc = _store(config, settings, metadata_store)
    seed_worker_status(wsc, env_id, setup=_SETUP_FAILED_BLOB)
    cache.set_pod(
        env_id,
        LivePod(
            phase="Running",
            ready=True,
            deployment_id=_STALE_DEPLOYMENT_ID,
            container_restarts=frozenset({("esp-idf", 1)}),
            container_names=frozenset({"postgres", "minio", "esp-idf"}),
        ),
    )

    env = store.get(env_id)
    assert [i.title for i in env.issues] == [
        store_module._STALE_WORKER_TITLE,
        store_module._TOOL_RESTARTED_TITLE,
        store_module._SETUP_FAILED_TITLE,
    ]
    assert store.get(env_id).issues == env.issues  # stable across reads on identical state
