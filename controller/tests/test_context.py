"""Readiness probe truth (slice 007, CT-03) — the freshness signal flows through
``context.readiness()`` → ``/readyz``.

Driven through the standard ``make_context`` fixture with an injected fake clock (M-2), so
a stale watch is exercised without monkeypatching ``WatchLoop.is_alive``.
"""

from __future__ import annotations

import threading
from dataclasses import replace
from typing import Any

from kubecoder_contracts import Manifest
from kubecoder_controller.config import ControllerConfig, Settings
from kubecoder_controller.constants import DEPLOYMENT_ID_ANNOTATION
from kubecoder_controller.metadata import MetadataStore
from kubecoder_controller.podcomposer import PodComposer
from kubecoder_controller.watch import STALENESS_DEADLINE_SECONDS

from .conftest import (
    SAMPLE_MANIFEST,
    FakeCoreV1,
    make_context,
    seed_secret_catalog,
)

ENV_ID = "pvginkel-da-abc"


class _Clock:
    def __init__(self, start: float = 1000.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


class _BlockingWatch:
    """A Watch stand-in whose stream blocks on a shared stop event — so the watch threads
    stay alive but never re-freshen the activity clock after ``start()``'s seed (keeping the
    freshness assertions deterministic against the injected clock)."""

    def __init__(self, stop: threading.Event) -> None:
        self._stop = stop

    def stream(self, _list_fn: Any, _namespace: str, **_kwargs: Any):
        self._stop.wait(timeout=5.0)
        return
        yield  # pragma: no cover — make this a generator

    def stop(self) -> None:
        pass


def _blocking_factory(loop: Any) -> Any:
    return lambda: _BlockingWatch(loop._stop)


def test_readiness_ready_when_watch_fresh_and_alive(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # Regression guard (TS-02-01): a fresh+alive watch still reads ready.
    clock = _Clock()
    context = make_context(config, settings, metadata_store, core_v1=FakeCoreV1(), clock=clock)
    context.watch._watch_factory = _blocking_factory(context.watch)
    context.watch.start()
    try:
        ready, checks = context.readiness()
        assert ready is True
        assert checks["watchAlive"] is True
        assert checks["cacheSynced"] is True
    finally:
        context.watch.stop()


def test_readiness_not_ready_when_watch_stale(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # TS-02-02: a running-but-stale watch (clock advanced past the deadline) reads not-ready.
    clock = _Clock()
    context = make_context(config, settings, metadata_store, core_v1=FakeCoreV1(), clock=clock)
    context.watch._watch_factory = _blocking_factory(context.watch)
    context.watch.start()
    try:
        clock.advance(STALENESS_DEADLINE_SECONDS + 1)
        ready, checks = context.readiness()
        assert ready is False
        assert checks["watchAlive"] is False
    finally:
        context.watch.stop()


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


# --- slice 058: dead-weight detector + cleanup + shared-repo GC wiring (TS-12) ----------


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
    # TS-12-01: the store carries a DeadWeightDetector; the cleanup service + the GC loop are on
    # the context — driven through the REAL composition root.
    from kubecoder_controller.context import build_context
    from kubecoder_controller.dead_weight import DeadWeightDetector
    from kubecoder_controller.k8s import K8sClient
    from kubecoder_controller.repo_cleanup_service import RepoCleanupService
    from kubecoder_controller.shared_repo_gc import SharedRepoGCLoop

    k8s = K8sClient(settings.namespace, FakeCoreV1(), None)
    context = build_context(settings, config, k8s)

    assert isinstance(context.store._detector, DeadWeightDetector)
    assert isinstance(context.repo_cleanup_service, RepoCleanupService)
    assert isinstance(context.shared_repo_gc_loop, SharedRepoGCLoop)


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
            None,
            catalog_names=composer.catalog_names(),
        )
        return composed.pod["metadata"]["annotations"][DEPLOYMENT_ID_ANNOTATION]

    core = FakeCoreV1()
    seed_secret_catalog(core, name=settings.catalog_secret_name)
    k8s = K8sClient(settings.namespace, core, None)
    production = build_context(settings, config, k8s)
    assert _stamp(production.env_service._composer) == settings.deployment_id
    # ONE composer serves both the create and the sync path, so a /sync candidate carries it too.
    assert production.sync_service._composer is production.env_service._composer

    test_root = make_context(config, settings, metadata_store, core_v1=FakeCoreV1())
    assert _stamp(test_root.env_service._composer) == settings.deployment_id


def test_both_composition_roots_wire_the_quarantine_to_the_error_emit(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # Slice 063: a poison metadata.json is repaired at the read and the REPAIR is what emits, so a
    # root that forgot the wiring degrades silently — the store keeps its default no-op listener,
    # the env still reads back as errored, and the whole suite stays green while the operator is
    # never told. Both roots must bind it, and the test root must stay equivalent to production.
    from kubecoder_controller.context import build_context
    from kubecoder_controller.events import EventReconciler
    from kubecoder_controller.k8s import K8sClient

    k8s = K8sClient(settings.namespace, FakeCoreV1(), None)
    production = build_context(settings, config, k8s)
    test_root = make_context(config, settings, metadata_store, core_v1=FakeCoreV1())

    for context in (production, test_root):
        assert context.metadata_store.on_quarantine.__func__ is EventReconciler.emit_error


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


def test_lifespan_starts_and_stops_shared_repo_gc(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # TS-12-02: the wired lifespan runs a startup GC due-check kick and starts/stops the GC loop,
    # mirroring the recovery loop.
    from fastapi.testclient import TestClient

    from kubecoder_controller.app import create_app

    context = make_context(config, settings, metadata_store, core_v1=FakeCoreV1())
    calls: list[str] = []
    context.shared_repo_gc.run_gc_pass = lambda: calls.append("kick")  # type: ignore[method-assign]
    context.shared_repo_gc_loop.start = lambda: calls.append("start")  # type: ignore[method-assign]
    context.shared_repo_gc_loop.stop = lambda: calls.append("stop")  # type: ignore[method-assign]

    with TestClient(create_app(context)):
        assert "kick" in calls  # startup due-check kick ran
        assert "start" in calls  # the periodic loop was started
        assert calls.index("kick") < calls.index("start")  # kick before the loop
    assert "stop" in calls  # loop stopped on lifespan exit
