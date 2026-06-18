from __future__ import annotations

from datetime import UTC, datetime

from kubecoder_contracts import (
    EnvironmentDeletedData,
    EventEnvelope,
    EventType,
)
from kubecoder_controller.config import ControllerConfig, Settings
from kubecoder_controller.events import EventEmitter, EventReconciler
from kubecoder_controller.live import LiveCache, LivePod
from kubecoder_controller.metadata import EnvOp, MetadataStore

from .conftest import write_env

# --- EventReconciler (status-transition → event) ---------------------------------------


class CaptureEmitter:
    def __init__(self) -> None:
        self.events: list[EventEnvelope] = []

    def emit(self, envelope: EventEnvelope) -> None:
        self.events.append(envelope)


def _reconciler(config: ControllerConfig, settings: Settings, meta: MetadataStore):
    from kubecoder_controller.store import EnvironmentStore

    cache = LiveCache()
    store = EnvironmentStore(config, settings, meta, cache)
    emitter = CaptureEmitter()
    return EventReconciler(store, meta, emitter), cache, emitter


def _ready_pod() -> LivePod:
    return LivePod(phase="Running", ready=True, node_name="srvk8s4", pod_ip="10.0.0.1")


def test_create_then_ready_emits_provisioning_then_ready(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    rec, cache, emitter = _reconciler(config, settings, metadata_store)
    write_env(metadata_store, "e-1", "pvginkel/DA", op=EnvOp.create)

    rec.reconcile("e-1")  # provisioning (no pod)
    cache.set_pod("e-1", _ready_pod())
    rec.reconcile("e-1")  # ready

    assert [e.type for e in emitter.events] == [EventType.provisioning, EventType.ready]
    assert emitter.events[-1].data.env_id == "e-1"


def test_start_reaching_ready_emits_started(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    rec, cache, emitter = _reconciler(config, settings, metadata_store)
    write_env(metadata_store, "e-2", "pvginkel/DA", op=EnvOp.start)

    rec.reconcile("e-2")  # starting → no event
    cache.set_pod("e-2", _ready_pod())
    rec.reconcile("e-2")  # started

    assert [e.type for e in emitter.events] == [EventType.started]


def test_stop_emits_stopped_when_pod_goes(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    rec, cache, emitter = _reconciler(config, settings, metadata_store)
    write_env(metadata_store, "e-3", "pvginkel/DA", op=EnvOp.create)
    cache.set_pod("e-3", _ready_pod())
    rec.baseline()  # running, no emit

    metadata_store.set_op("e-3", EnvOp.stop)
    rec.reconcile("e-3")  # stopping (pod still present) → no event
    cache.set_pod("e-3", None)
    rec.reconcile("e-3")  # stopped

    assert [e.type for e in emitter.events] == [EventType.stopped]


def test_recorded_error_emits_error(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    from kubecoder_contracts import ErrorInfo

    rec, _cache, emitter = _reconciler(config, settings, metadata_store)
    write_env(metadata_store, "e-4", "pvginkel/DA", op=EnvOp.create)
    metadata_store.set_error(
        "e-4", ErrorInfo(type="internal", title="boom", time=datetime.now(UTC))
    )

    rec.reconcile("e-4")
    assert [e.type for e in emitter.events] == [EventType.error]


def test_baseline_suppresses_reemission_on_restart(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    rec, cache, emitter = _reconciler(config, settings, metadata_store)
    write_env(metadata_store, "e-5", "pvginkel/DA", op=EnvOp.create)
    cache.set_pod("e-5", _ready_pod())

    rec.baseline()  # already running → record without emitting
    rec.reconcile("e-5")  # still running → no event

    assert emitter.events == []


def test_reconcile_dedups_same_status(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    rec, _cache, emitter = _reconciler(config, settings, metadata_store)
    write_env(metadata_store, "e-6", "pvginkel/DA", op=EnvOp.create)

    rec.reconcile("e-6")
    rec.reconcile("e-6")  # unchanged provisioning

    assert [e.type for e in emitter.events] == [EventType.provisioning]


def test_emit_deleted_carries_envid_and_repo(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    rec, _cache, emitter = _reconciler(config, settings, metadata_store)
    rec.emit_deleted("e-7", "pvginkel/DA")
    assert emitter.events[0].type == EventType.deleted
    assert emitter.events[0].data.env_id == "e-7"
    assert emitter.events[0].data.repo == "pvginkel/DA"


# --- EventEmitter (queued, retried fan-out) --------------------------------------------


def _envelope() -> EventEnvelope:
    return EventEnvelope(
        id="evt-1",
        type=EventType.deleted,
        time=datetime.now(UTC),
        env_id="e-1",
        data=EnvironmentDeletedData(env_id="e-1", repo="pvginkel/DA"),
    )


def test_deliver_fans_out_with_bearer_and_json() -> None:
    calls: list[tuple[str, str, dict[str, str]]] = []

    def send(url: str, body: str, headers: dict[str, str]) -> int:
        calls.append((url, body, headers))
        return 200

    emitter = EventEmitter(
        ["http://a/cb", "http://b/cb"], "shh", send=send, sleep=lambda _s: None
    )
    emitter.deliver(_envelope())

    assert [c[0] for c in calls] == ["http://a/cb", "http://b/cb"]
    assert all(c[2]["Authorization"] == "Bearer shh" for c in calls)
    assert all('"id":"evt-1"' in c[1] for c in calls)


def test_deliver_retries_then_succeeds() -> None:
    attempts = {"n": 0}

    def send(_url: str, _body: str, _headers: dict[str, str]) -> int:
        attempts["n"] += 1
        return 200 if attempts["n"] >= 3 else 503

    emitter = EventEmitter(["http://a/cb"], None, send=send, sleep=lambda _s: None)
    emitter.deliver(_envelope())
    assert attempts["n"] == 3  # two failures then success, no drop


def test_deliver_drops_after_max_attempts() -> None:
    attempts = {"n": 0}

    def send(_url: str, _body: str, _headers: dict[str, str]) -> int:
        attempts["n"] += 1
        raise ConnectionError("refused")

    emitter = EventEmitter(
        ["http://a/cb"], None, send=send, max_attempts=4, sleep=lambda _s: None
    )
    emitter.deliver(_envelope())  # never raises
    assert attempts["n"] == 4


def test_disabled_emitter_is_noop() -> None:
    emitter = EventEmitter([], None)
    assert emitter.enabled is False
    emitter.emit(_envelope())  # no URLs → silently dropped, no thread needed
