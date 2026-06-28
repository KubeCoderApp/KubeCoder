"""Stuck-environment recovery pass + loop (slice 023, #60; CT-01/02/04/05/06).

All fake-only: env folders seeded via ``write_env`` with a crafted ``op_set_at``, pod presence
driven directly on the ``LiveCache``, and a DATETIME-returning fake clock for the grace seam.

CLOCK TIMEBASE: the recovery grace compare is ``clock() - op_set_at`` where ``op_set_at`` is a
wall-clock ``datetime``, so the injected clock returns a ``datetime`` — NOT ``test_watch.py``'s
``FakeClock`` (a float for the watch's monotonic staleness seam). ``test_watch.py`` is a
reference for the daemon-loop SHAPE only.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

from kubecoder_contracts import EnvStatus, EventType
from kubecoder_controller.config import ControllerConfig, Settings
from kubecoder_controller.constants import LABEL_ENV_ID, LABEL_MANAGED_BY, MANAGED_BY
from kubecoder_controller.events import EventReconciler
from kubecoder_controller.live import LiveCache, LivePod, WorkerStatusCache
from kubecoder_controller.metadata import EnvOp, MetadataStore
from kubecoder_controller.recovery import GRACE, RecoveryLoop, RecoveryService
from kubecoder_controller.store import EnvironmentStore

from .conftest import FakeCoreV1, make_context, write_env

REPO = "pvginkel/DesignAssistant"
BASE = datetime(2026, 6, 21, 12, 0, 0, tzinfo=UTC)


class FakeClock:
    """A DATETIME-returning clock for the recovery grace seam (distinct from test_watch.py's
    float FakeClock — see the module docstring)."""

    def __init__(self, now: datetime = BASE) -> None:
        self.now = now

    def __call__(self) -> datetime:
        return self.now


class CaptureEmitter:
    """An EventEmitter-shaped stub that records every emitted envelope."""

    def __init__(self) -> None:
        self.events: list[Any] = []

    @property
    def enabled(self) -> bool:
        return True

    def emit(self, envelope: Any) -> None:
        self.events.append(envelope)


def _build(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> tuple[RecoveryService, LiveCache, EnvironmentStore, CaptureEmitter, FakeClock]:
    """A RecoveryService over real metadata store + cache + reconciler with a capturing
    emitter and an injected datetime clock (defaults to BASE)."""
    cache = LiveCache()
    store = EnvironmentStore(config, settings, metadata_store, cache, WorkerStatusCache())
    emitter = CaptureEmitter()
    reconciler = EventReconciler(store, metadata_store, emitter)
    clock = FakeClock()
    recovery = RecoveryService(metadata_store, cache, reconciler, clock=clock)
    return recovery, cache, store, emitter, clock


def _ready_pod() -> LivePod:
    return LivePod(phase="Running", ready=True, node_name="srvk8s4")


def _cluster_pod(env_id: str) -> dict:
    """A healthy running pod as the cluster hands it to the watch resync (env-id labelled), so
    ``watch.start()`` warms it into the cache."""
    return {
        "metadata": {"labels": {LABEL_MANAGED_BY: MANAGED_BY, LABEL_ENV_ID: env_id}},
        "status": {
            "phase": "Running",
            "conditions": [{"type": "Ready", "status": "True"}],
        },
        "spec": {"node_name": "srvk8s4"},
    }


def _error_types(emitter: CaptureEmitter) -> list[EventType]:
    return [e.type for e in emitter.events]


# --- TS-01: detection + record-error ---------------------------------------------------


def test_within_grace_is_not_stuck(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # TS-01-01: op=start, no pod, no error, op_set_at exactly GRACE-1s old → NOT stuck.
    recovery, _cache, store, emitter, _clock = _build(config, settings, metadata_store)
    write_env(
        metadata_store,
        "env-grace",
        REPO,
        op=EnvOp.start,
        op_set_at=BASE - timedelta(seconds=GRACE - 1),
    )

    recovery.recover_stuck()

    assert metadata_store.read("env-grace").last_error is None
    assert store.get("env-grace").status == EnvStatus.starting
    assert EventType.error not in _error_types(emitter)


def test_at_grace_boundary_is_stuck(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # TS-01-02: op=start, no pod, no error, op_set_at exactly GRACE old (boundary) → stuck.
    recovery, _cache, store, _emitter, _clock = _build(config, settings, metadata_store)
    write_env(
        metadata_store,
        "env-boundary",
        REPO,
        op=EnvOp.start,
        op_set_at=BASE - timedelta(seconds=GRACE),
    )

    assert store.get("env-boundary").status == EnvStatus.starting  # before the pass
    recovery.recover_stuck()

    assert metadata_store.read("env-boundary").last_error is not None
    assert store.get("env-boundary").status == EnvStatus.error  # after the pass


def test_create_past_grace_records_clear_error(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # TS-01-03: op=create, no pod, no error, past grace → error recorded with a clear cause +
    # the env derives error + status_reason carries the detail + an environment.error emits.
    recovery, _cache, store, emitter, _clock = _build(config, settings, metadata_store)
    write_env(
        metadata_store,
        "env-create",
        REPO,
        op=EnvOp.create,
        op_set_at=BASE - timedelta(seconds=GRACE + 120),
    )

    recovery.recover_stuck()

    meta = metadata_store.read("env-create")
    assert meta.last_error is not None
    assert meta.last_error.type == "internal"
    assert "interrupted" in meta.last_error.title.lower()
    assert meta.last_error.detail and "pod" in meta.last_error.detail.lower()
    env = store.get("env-create")
    assert env.status == EnvStatus.error
    assert env.status_reason == meta.last_error.detail
    assert EventType.error in _error_types(emitter)


def test_already_errored_env_is_skipped_no_thrash(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # TS-01-04: an env recovered on a prior pass (last_error set) is already error → skipped on
    # every subsequent pass, with no second set_error and no re-emit (D2 no anti-thrash needed).
    recovery, _cache, store, emitter, _clock = _build(config, settings, metadata_store)
    write_env(
        metadata_store,
        "env-errored",
        REPO,
        op=EnvOp.create,
        op_set_at=BASE - timedelta(seconds=GRACE + 600),
    )
    recovery.recover_stuck()  # first pass records the error
    error_meta = metadata_store.read("env-errored")
    assert error_meta.last_error is not None
    first_error_time = error_meta.last_error.time
    emitter.events.clear()

    recovery.recover_stuck()  # second pass

    again = metadata_store.read("env-errored")
    assert again.last_error.time == first_error_time  # not re-stamped
    assert store.get("env-errored").status == EnvStatus.error
    assert emitter.events == []  # no second emission


def test_representative_mix_only_stuck_env_recovered(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # TS-01-05: a mix of envs — only the genuinely stuck one gets set_error; all others untouched.
    recovery, cache, store, emitter, _clock = _build(config, settings, metadata_store)

    # running env (op=start/create with a ready pod)
    write_env(metadata_store, "env-running", REPO, op=EnvOp.create,
              op_set_at=BASE - timedelta(seconds=GRACE + 10))
    cache.set_pod("env-running", _ready_pod())
    # stopped env (op=stop, no pod) — derives stopped, not a bring-up op
    write_env(metadata_store, "env-stopped", REPO, op=EnvOp.stop,
              op_set_at=BASE - timedelta(seconds=GRACE + 10))
    # create env WITH a pod present (still provisioning, not stuck)
    write_env(metadata_store, "env-create-pod", REPO, op=EnvOp.create,
              op_set_at=BASE - timedelta(seconds=GRACE + 10))
    cache.set_pod("env-create-pod", LivePod(phase="Pending", ready=False))
    # start env within grace (in-flight, not stuck)
    write_env(metadata_store, "env-young", REPO, op=EnvOp.start,
              op_set_at=BASE - timedelta(seconds=GRACE - 30))
    # delete env (op=delete) — never stuck
    write_env(metadata_store, "env-deleting", REPO, op=EnvOp.delete,
              op_set_at=BASE - timedelta(seconds=GRACE + 10))
    # the one genuinely stuck env
    write_env(metadata_store, "env-stuck", REPO, op=EnvOp.start,
              op_set_at=BASE - timedelta(seconds=GRACE + 10))

    recovery.recover_stuck()

    assert store.get("env-stuck").status == EnvStatus.error
    for env_id in ("env-running", "env-stopped", "env-create-pod", "env-young", "env-deleting"):
        assert metadata_store.read(env_id).last_error is None, env_id
    # exactly one error event, for the stuck env
    error_events = [e for e in emitter.events if e.type == EventType.error]
    assert len(error_events) == 1
    assert error_events[0].env_id == "env-stuck"


def test_iterates_uncached_env_folders(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # TS-01-06: an env never seen by the watch (no cache entry at all — the #60 create-before-
    # Service case) is iterated via list_env_ids() and recovered.
    recovery, cache, store, _emitter, _clock = _build(config, settings, metadata_store)
    write_env(metadata_store, "env-uncached", REPO, op=EnvOp.create,
              op_set_at=BASE - timedelta(seconds=GRACE + 10))
    # a cached, healthy env coexists so the pass is not trivially single-env
    write_env(metadata_store, "env-cached", REPO, op=EnvOp.create,
              op_set_at=BASE - timedelta(seconds=GRACE + 10))
    cache.set_pod("env-cached", _ready_pod())

    assert cache.get_pod("env-uncached") is None  # never seen by the watch
    recovery.recover_stuck()

    assert store.get("env-uncached").status == EnvStatus.error
    assert metadata_store.read("env-cached").last_error is None


# --- TS-02: loop + startup-kick wiring -------------------------------------------------


def test_loop_tick_reaches_recover_stuck(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # TS-02-01: the directly-callable _tick_once reaches recover_stuck and recovers a stuck env.
    recovery, _cache, store, _emitter, _clock = _build(config, settings, metadata_store)
    write_env(metadata_store, "env-loop", REPO, op=EnvOp.create,
              op_set_at=BASE - timedelta(seconds=GRACE + 10))
    loop = RecoveryLoop(recovery)

    loop._tick_once()

    assert store.get("env-loop").status == EnvStatus.error


def test_loop_tick_swallows_pass_exception() -> None:
    # The loop's _tick_once never propagates a pass failure (so a bad pass can't kill the loop).
    class Boom:
        def recover_stuck(self) -> None:
            raise RuntimeError("boom")

    loop = RecoveryLoop(Boom())  # type: ignore[arg-type]
    loop._tick_once()  # must not raise


def test_lifespan_startup_kick_recovers_stuck_env(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # TS-02-02: the wired lifespan (watch.start warms the cache, then the startup recovery kick)
    # recovers a stuck env on startup — through the wired path, not a direct call (CT-05).
    #
    # ORDERING GUARD: a healthy running env (folder past grace, op=create, BUT a live pod the
    # cluster already runs) sits alongside the stuck env. The watch resync warms that pod into
    # the cache from FakeCoreV1.list_pods(); the kick then reads it pod-bearing and leaves it
    # alone. If the kick ran BEFORE watch.start() warmed the cache, the healthy env would read
    # pod-less and be WRONGLY errored — so this assertion fails on a swapped warm/kick order.
    from fastapi.testclient import TestClient

    from kubecoder_controller.app import create_app

    write_env(metadata_store, "env-startup", REPO, op=EnvOp.start,
              op_set_at=BASE - timedelta(seconds=GRACE + 10))
    write_env(metadata_store, "env-healthy", REPO, op=EnvOp.create,
              op_set_at=BASE - timedelta(seconds=GRACE + 10))
    core = FakeCoreV1(pods=[_cluster_pod("env-healthy")])
    context = make_context(
        config, settings, metadata_store, core_v1=core, recovery_clock=FakeClock()
    )

    with TestClient(create_app(context)):  # enters the lifespan → watch.start + recovery kick
        assert context.store.get("env-startup").status == EnvStatus.error
        # warmed cache → the healthy running env is NOT mass-errored by a pre-warm kick
        assert context.cache.get_pod("env-healthy") is not None
        assert metadata_store.read("env-healthy").last_error is None
        assert context.store.get("env-healthy").status != EnvStatus.error
    # the loop was stopped cleanly on lifespan exit
    assert context.recovery_loop._stop.is_set()


def test_loop_stop_exits_thread_cleanly(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # TS-02-03: stop() sets the _stop Event so the daemon thread exits cleanly (no lingering
    # thread), mirroring the watch shutdown contract.
    recovery, _cache, _store, _emitter, _clock = _build(config, settings, metadata_store)
    loop = RecoveryLoop(recovery, tick=0.01)
    loop.start()
    loop.stop()
    loop._thread.join(timeout=2.0)
    assert loop._stop.is_set()
    assert not loop._thread.is_alive()
