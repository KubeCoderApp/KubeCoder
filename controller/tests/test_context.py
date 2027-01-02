"""Readiness probe truth (slice 007, CT-03) — the freshness signal flows through
``context.readiness()`` → ``/readyz``.

Driven through the standard ``make_context`` fixture with an injected fake clock (M-2), so
a stale watch is exercised without monkeypatching ``WatchLoop.is_alive``.
"""

from __future__ import annotations

import asyncio
from dataclasses import replace
from pathlib import Path

import pytest

from kubecoder_contracts import Manifest, UsageStaleReason
from kubecoder_controller.config import (
    CodeTunnelConfig,
    ControllerConfig,
    PlacementConfig,
    Settings,
)
from kubecoder_controller.constants import DEPLOYMENT_ID_ANNOTATION
from kubecoder_controller.metadata import MetadataStore
from kubecoder_controller.podcomposer import PodComposer
from kubecoder_controller.watch import STALENESS_DEADLINE_SECONDS

from .conftest import (
    IMAGE_BUILDER_CONFIG_BLOCK,
    SAMPLE_CONFIG,
    SAMPLE_MANIFEST,
    FakeCoreV1,
    make_context,
    parked_watch,
    seed_secret_catalog,
    storage_aligned_config,
)

ENV_ID = "pvginkel-da-abc"


class _Clock:
    def __init__(self, start: float = 1000.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


def test_readiness_ready_when_watch_fresh_and_alive(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # Regression guard (TS-02-01): a fresh+alive watch still reads ready.
    clock = _Clock()
    context = make_context(config, settings, metadata_store, core_v1=FakeCoreV1(), clock=clock)
    with parked_watch(context.watch):
        context.watch.start()
        ready, checks = context.readiness()
        assert ready is True
        assert checks["watchAlive"] is True
        assert checks["cacheSynced"] is True


def test_readiness_not_ready_when_watch_stale(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # TS-02-02: a running-but-stale watch (clock advanced past the deadline) reads not-ready.
    clock = _Clock()
    context = make_context(config, settings, metadata_store, core_v1=FakeCoreV1(), clock=clock)
    with parked_watch(context.watch):
        context.watch.start()
        clock.advance(STALENESS_DEADLINE_SECONDS + 1)
        ready, checks = context.readiness()
        assert ready is False
        assert checks["watchAlive"] is False


def test_worker_status_cache_is_single_shared_instance(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # TS-08-01 (CT-02, slice 044): one WorkerStatusCache is constructed and injected into BOTH the
    # store (the projection reader) and the notification manager (the SSE /status-pull writer), so
    # what the projection reads is exactly what the refresh path writes — driven through the REAL
    # build_context composition root, not make_context.
    from kubecoder_controller.context import build_context
    from kubecoder_controller.k8s import K8sClient

    k8s = K8sClient(settings.namespace, FakeCoreV1(), None)
    context = build_context(settings, config, k8s)
    shared = context.worker_status_cache
    assert context.store._worker_status_cache is shared
    assert context.notifications._worker_status_cache is shared


# --- slice 058: dead-weight detector + cleanup wiring (TS-12) ---------------------------


def test_build_context_wires_dedicated_sessions_stream_client(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # 075 (CT-30): the headless response-SSE passthrough rides a DEDICATED streaming client whose
    # read timeout exceeds the worker's 20 s heartbeat — a distinct client from the shared 15 s
    # worker client (which would kill a quiet-but-alive stream between heartbeats). Driven through
    # the REAL composition root.
    from kubecoder_controller.context import build_context
    from kubecoder_controller.k8s import K8sClient
    from kubecoder_controller.notifications import STREAM_TIMEOUT

    k8s = K8sClient(settings.namespace, FakeCoreV1(), None)
    context = build_context(settings, config, k8s)

    stream_client = context.sessions_stream_http_client
    assert stream_client is not None
    assert stream_client is not context.worker_http_client  # not the shared 15 s client
    assert stream_client.timeout.read == STREAM_TIMEOUT.read  # ~60 s
    assert stream_client.timeout.read > 20  # exceeds the worker heartbeat interval


def test_build_context_wires_project_service_on_dedicated_long_timeout_client(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # 076: the per-env project-command proxy is wired on the context on a DEDICATED worker client
    # whose long read timeout outlives a minutes-long build/test/setup — a DISTINCT client from the
    # shared 15 s worker client (which would abort a still-running command as a spurious 502
    # worker-unreachable). Statelessness is unaffected (no store/cache for it). Driven through the
    # REAL composition root.
    from kubecoder_controller.context import (
        PROJECT_COMMAND_TIMEOUT,
        WORKER_TIMEOUT_SECONDS,
        build_context,
    )
    from kubecoder_controller.k8s import K8sClient
    from kubecoder_controller.projects import ProjectService

    k8s = K8sClient(settings.namespace, FakeCoreV1(), None)
    context = build_context(settings, config, k8s)

    assert isinstance(context.project_service, ProjectService)
    project_client = context.project_service._worker._client
    assert project_client is context.project_worker_http_client
    assert project_client is not context.worker_http_client  # not the shared 15 s client
    assert project_client.timeout.read == PROJECT_COMMAND_TIMEOUT.read
    assert project_client.timeout.read > WORKER_TIMEOUT_SECONDS  # outlives the 15 s ceiling


def test_build_context_wires_slice_058_services(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # TS-12-01: the store carries a DeadWeightDetector and the cleanup service is on the context —
    # driven through the REAL composition root.
    from kubecoder_controller.context import build_context
    from kubecoder_controller.dead_weight import DeadWeightDetector
    from kubecoder_controller.k8s import K8sClient
    from kubecoder_controller.repo_cleanup_service import RepoCleanupService

    k8s = K8sClient(settings.namespace, FakeCoreV1(), None)
    context = build_context(settings, config, k8s)

    assert isinstance(context.store._detector, DeadWeightDetector)
    assert isinstance(context.repo_cleanup_service, RepoCleanupService)


def test_build_context_wires_the_digest_resolver_on_the_configs_registries_and_facility_images(
    settings: Settings,
) -> None:
    # 231 (D274): the bring-up's digest resolver is built on the config's registries and keeps every
    # facility reference the config names. The resolver drops a reference on no configured host, so
    # the config puts facility images on two configured registries — the image builder's alone on
    # the second — or a resolver built on fewer registries or references could not be told apart.
    # Driven through the REAL composition root.
    from kubecoder_controller.context import build_context
    from kubecoder_controller.k8s import K8sClient
    from kubecoder_controller.podcomposer import deployment_facility_images

    config = ControllerConfig.model_validate(
        {
            **SAMPLE_CONFIG,
            "digestRegistries": [
                {"host": "registry:5000", "plainHttp": True},
                {"host": "registry.gitlab.com"},
            ],
            "kaniko": IMAGE_BUILDER_CONFIG_BLOCK,
        }
    )
    facility = deployment_facility_images(config)
    assert IMAGE_BUILDER_CONFIG_BLOCK["image"] in facility
    assert SAMPLE_CONFIG["images"]["localHome"] in facility

    k8s = K8sClient(settings.namespace, FakeCoreV1(), None)
    context = build_context(settings, config, k8s)

    assert context.env_service is not None
    resolver = context.env_service._image_digests
    assert resolver._registries == {r.host: r for r in config.digest_registries}
    assert resolver._configured == facility
    assert resolver._k8s is k8s


def test_both_composition_roots_bind_the_settings_deployment_id(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # Slice 083 (CT-04/D156): the composer takes its namespace and deployment id as same-typed
    # strings POSITIONALLY, and the required-parameter choice only closes *omission* — nothing else
    # rejects a mis-BIND. Bound to (say) the namespace, every env pod would carry a stamp that is
    # identical on every deploy, so task 04's boot pass would see a "fresh" stamp everywhere and
    # roll NOTHING, for ever — silently, with the whole suite green. (Slice 099 narrowed the hazard:
    # the catalog argument is a ``SecretCatalog`` now, not a third bare string, so it can no longer
    # be swapped with either of these two.) So drive the REAL production root (``build_context`` —
    # the only one that composes a pod in the cluster) with a deployment id distinct from every
    # other Settings string, and read the stamp back off a composed pod. The test (``make_context``)
    # must stay equivalent, or every composer test in the suite exercises a differently-wired
    # composer than production.
    from kubecoder_controller.context import build_context
    from kubecoder_controller.k8s import K8sClient

    settings = replace(settings, deployment_id="deployment-id-and-no-other-settings-field")

    def _stamp(composer: PodComposer) -> str:
        composed = composer.compose(
            ENV_ID,
            "pvginkel/DesignAssistant",
            Manifest.model_validate(SAMPLE_MANIFEST),
            "tok",
            f"{ENV_ID}.self-tok",
            "checksum-key",
            None,
            catalog_names=composer.catalog_names(),
        )
        return composed.pod["metadata"]["annotations"][DEPLOYMENT_ID_ANNOTATION]

    core = FakeCoreV1()
    seed_secret_catalog(core, name=settings.catalog_secret_name)
    k8s = K8sClient(settings.namespace, core, None)
    production = build_context(settings, config, k8s)
    assert _stamp(production.env_service._composer) == settings.deployment_id

    test_root = make_context(config, settings, metadata_store, core_v1=FakeCoreV1())
    assert _stamp(test_root.env_service._composer) == settings.deployment_id


def test_both_composition_roots_agree_on_the_node_of_an_empty_placement(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # The gate admits on a node and the composer binds the pod to one, each off its own copy of the
    # settings' node name. A root that hands the composer another string, or none, would admit on
    # one node and land on another, or refuse every pod.
    from kubecoder_controller.context import build_context
    from kubecoder_controller.k8s import K8sClient

    settings = replace(settings, node_name="node-name-and-no-other-settings-field")
    config = config.model_copy(update={"placement": PlacementConfig()})

    def _bound_to(composer: PodComposer) -> list[str]:
        pod = composer.compose(
            ENV_ID,
            "pvginkel/DesignAssistant",
            Manifest.model_validate(SAMPLE_MANIFEST),
            "tok",
            f"{ENV_ID}.self-tok",
            "checksum-key",
            None,
            catalog_names=composer.catalog_names(),
        ).pod
        required = pod["spec"]["affinity"]["nodeAffinity"][
            "requiredDuringSchedulingIgnoredDuringExecution"
        ]
        [term] = required["nodeSelectorTerms"]
        [match] = term["matchFields"]
        return match["values"]

    core = FakeCoreV1()
    seed_secret_catalog(core, name=settings.catalog_secret_name)
    production = build_context(settings, config, K8sClient(settings.namespace, core, None))
    test_root = make_context(config, settings, metadata_store, core_v1=FakeCoreV1())
    for context in (production, test_root):
        assert _bound_to(context.env_service._composer) == [settings.node_name]
        assert context.capacity.target_node() == settings.node_name


def test_both_composition_roots_share_one_own_address(
    settings: Settings, metadata_store: MetadataStore
) -> None:
    # The watch feeds one instance and everything that links to KubeCoder reads it: a root that gave
    # the composer or the projection another would keep them without an address for good, silently.
    from kubecoder_controller.context import build_context
    from kubecoder_controller.k8s import K8sClient

    config = ControllerConfig.model_validate({**SAMPLE_CONFIG, "externalBaseUrl": ""})
    settings = replace(settings, external_service="kubecoder-external")
    k8s = K8sClient(settings.namespace, FakeCoreV1(), None)
    production = build_context(settings, config, k8s)
    test_root = make_context(config, settings, metadata_store, core_v1=FakeCoreV1())
    for context in (production, test_root):
        own = context.own_address
        assert own.service_name == "kubecoder-external"
        assert context.watch._own_address is own
        assert context.store._builder._own_address is own
        assert context.env_service._composer._own_address is own


def test_both_composition_roots_wire_the_quarantine_to_the_repair_publish(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # Slice 063: a poison metadata.json is repaired at the read and the REPAIR is what publishes, so
    # a root that forgot the wiring degrades silently — the store keeps its default no-op listener,
    # the env still reads back as errored, and the whole suite stays green while no client is ever
    # sent it. Both roots must bind it, and the test root must stay equivalent to production.
    from kubecoder_controller.change_reconciler import ChangeReconciler
    from kubecoder_controller.context import build_context
    from kubecoder_controller.k8s import K8sClient

    k8s = K8sClient(settings.namespace, FakeCoreV1(), None)
    production = build_context(settings, config, k8s)
    test_root = make_context(config, settings, metadata_store, core_v1=FakeCoreV1())

    for context in (production, test_root):
        assert context.metadata_store.on_quarantine.__func__ is ChangeReconciler.publish_repaired


def test_both_composition_roots_wire_the_replay_union_to_the_metadata_store(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # Slice 063: the reconnect replay drives the caches ∪ the durably-known env-ids. A root that
    # forgot the union source degrades silently — the replay still runs, still reconciles every
    # cached env, and only the envs in NEITHER cache (a port-less env whose pod vanished during a
    # stream gap) are quietly left un-reconciled. Both roots must bind it to the store they own.
    from kubecoder_controller.context import build_context
    from kubecoder_controller.k8s import K8sClient

    k8s = K8sClient(settings.namespace, FakeCoreV1(), None)
    production = build_context(settings, config, k8s)
    test_root = make_context(config, settings, metadata_store, core_v1=FakeCoreV1())

    for context in (production, test_root):
        assert context.watch._known_env_ids == context.metadata_store.list_env_ids


@pytest.mark.parametrize("enabled", [True, False])
def test_both_composition_roots_wire_the_tunnel_gate_from_config(
    enabled: bool,
    config: ControllerConfig,
    settings: Settings,
    metadata_store: MetadataStore,
) -> None:
    # Slice 171: ``code_tunnel.enabled`` is the gate on the reservation service, and every test that
    # exercises it reaches the service through the test root or hand-builds one of its own
    # (``test_environment_service.py``, ``test_tunnel_reservations.py``) — so a production-only
    # mistake ships green. A production root that stopped reading the config would claim tunnel
    # slots on a deployment with the tunnel switched off, recycle other envs' reservations at the
    # cap, and file "no code-tunnel slot is available" warnings on environments that get no tunnel.
    # Both roots must read the same config value, so drive both with a config that pins every
    # neighbouring source away from it: BOTH parametrisations run (a hardcoded literal fails one),
    # ``auto_start`` is the inverse of ``enabled`` (the adjacent bool cannot stand in), and
    # ``max_tunnels`` — the sibling constructor argument, on the same untested side of the
    # duplication — is off its default.
    from kubecoder_controller.context import build_context
    from kubecoder_controller.k8s import K8sClient

    config = config.model_copy(
        update={
            "code_tunnel": CodeTunnelConfig(enabled=enabled, auto_start=not enabled),
            "max_tunnels": 7,
        }
    )

    k8s = K8sClient(settings.namespace, FakeCoreV1(), None)
    production = build_context(settings, config, k8s)
    test_root = make_context(config, settings, metadata_store, core_v1=FakeCoreV1())

    for context in (production, test_root):
        assert context.tunnel_reservations._tunnel_enabled is enabled
        assert context.tunnel_reservations._max_tunnels == 7


def test_both_composition_roots_wire_the_enrollment_seed_to_the_pending_set(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # Slice 187: the fleet stream's connect seed is an assigned seam with a no-op default, so a root
    # that forgot the wiring degrades silently — the hub keeps ``_no_pending_enrollments``, every
    # subscriber connects seeded with nothing, and the whole suite stays green while a bot that
    # reconnects inside a parked request's window is never told about it (V17). Both roots must bind
    # it to the pending set they own, and the test root must stay equivalent to production.
    from kubecoder_controller.context import build_context
    from kubecoder_controller.k8s import K8sClient

    k8s = K8sClient(settings.namespace, FakeCoreV1(), None)
    production = build_context(settings, config, k8s)
    test_root = make_context(config, settings, metadata_store, core_v1=FakeCoreV1())

    for context in (production, test_root):
        parked = context.enrollments.park("laptop", replaces_existing=False)
        assert context.fleet_stream_hub.pending_enrollments() == (parked,)


def test_both_composition_roots_wire_the_usage_seed_to_the_poll(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore, tmp_path: Path
) -> None:
    # Slice 251: the usage seed is the same kind of assigned seam — the hub's default
    # ``_no_usage_reading`` seeds nothing, so a root that forgot the wiring connects every
    # subscriber without the reading until it next changes, with the whole suite green (V04). Both
    # roots must bind it to the poll's reading as it stands, not a copy taken at wiring. The share
    # is the temp dir, which holds no credential, so the poll makes no call.
    from kubecoder_controller.context import build_context
    from kubecoder_controller.k8s import K8sClient

    config = storage_aligned_config(config, tmp_path / "zfs")
    k8s = K8sClient(settings.namespace, FakeCoreV1(), None)
    production = build_context(settings, config, k8s)
    test_root = make_context(config, settings, metadata_store, core_v1=FakeCoreV1())

    for context in (production, test_root):
        asyncio.run(context.usage.poll_once())
        assert context.usage.reading.stale_reason is UsageStaleReason.no_credential
        assert context.fleet_stream_hub.current_usage() is context.usage.reading


def test_both_composition_roots_wire_one_shutdown_mark_to_the_stuck_env_pass(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # Slice 217 (V19): the mark uvicorn's signal handler arms is ``context.shutdown`` (main.py) and
    # the one the pass consults is the ``StuckEnvService``'s, so a root that built a second instance
    # arms the guard nowhere — silently, with the whole suite green: the signalled controller
    # re-drives the env it just watched depart, its ``set_op`` clears the pod-alive marker, and the
    # replacement controller waits a fresh grace window and records a "no pod" error. Both roots
    # must bind ONE mark, and the test root must stay equivalent to production — every stand-down
    # test below the seam drives an injected mark and would pass against either shape.
    from kubecoder_controller.context import build_context
    from kubecoder_controller.k8s import K8sClient

    k8s = K8sClient(settings.namespace, FakeCoreV1(), None)
    production = build_context(settings, config, k8s)
    test_root = make_context(config, settings, metadata_store, core_v1=FakeCoreV1())

    for context in (production, test_root):
        assert context.stuck_env._shutdown is context.shutdown
        context.shutdown.mark()
        assert context.stuck_env._shutdown.marked
