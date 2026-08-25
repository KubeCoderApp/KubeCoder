from __future__ import annotations

import logging
import shutil
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from kubecoder_contracts import (
    Environment,
    EnvironmentDeletedData,
    EnvIssue,
    EnvMode,
    EnvStatus,
    EventEnvelope,
    EventType,
    IssueSeverity,
    SessionState,
    TunnelState,
)
from kubecoder_controller.config import ControllerConfig, Settings
from kubecoder_controller.env_state_stream import EnvStateHub
from kubecoder_controller.events import (
    LOG_INTERVAL_SECONDS,
    MAX_AGE_SECONDS,
    EventEmitter,
    EventReconciler,
    _detail_for,
)
from kubecoder_controller.fleet_stream import FleetStreamHub
from kubecoder_controller.live import LiveCache, LivePod, WorkerStatusCache, live_pod_from_obj
from kubecoder_controller.metadata import QUARANTINE_FILENAME, EnvOp, MetadataStore
from kubecoder_controller.notification_cursors import NotificationCursorStore
from kubecoder_controller.store import EnvironmentStore

from .conftest import (
    SAMPLE_CONFIG,
    SAMPLE_DEPLOYMENT_ID,
    SAMPLE_MANIFEST,
    SSHD_CONFIG_BLOCK,
    FakeCoreV1,
    _api_exception,
    make_context,
    make_store,
    seed_pod,
    seed_worker_status,
    write_corrupt_env,
    write_env,
)

# --- EventReconciler (status-transition → event) ---------------------------------------


class CaptureEmitter:
    def __init__(self) -> None:
        self.events: list[EventEnvelope] = []

    def emit(self, envelope: EventEnvelope) -> None:
        self.events.append(envelope)


def _cursors(meta: MetadataStore) -> NotificationCursorStore:
    """The fleet hub's cursor store on the test's own share root — the production wiring."""
    return NotificationCursorStore(meta.root)


def _reconciler(config: ControllerConfig, settings: Settings, meta: MetadataStore):

    cache = LiveCache()
    worker_status_cache = WorkerStatusCache()
    store = make_store(config, settings, meta, cache, worker_status_cache)
    emitter = CaptureEmitter()
    hub = EnvStateHub(store.get)
    rec = EventReconciler(store, meta, emitter, hub, FleetStreamHub(_cursors(meta)))
    return rec, cache, worker_status_cache, emitter


def _ready_pod() -> LivePod:
    # Stamped with the controller's own deployment id so the running env is not read as running a
    # stale worker (slice 110) — these fixtures model a current, freshly-composed pod.
    return LivePod(
        phase="Running",
        ready=True,
        node_name="srvk8s4",
        pod_ip="10.0.0.1",
        deployment_id=SAMPLE_DEPLOYMENT_ID,
    )


def _stale_worker_pod() -> LivePod:
    # A running pod composed by a PREVIOUS deployment — the store files one live warning for it
    # (slice 110), re-derived on every projection.
    return LivePod(
        phase="Running",
        ready=True,
        node_name="srvk8s4",
        pod_ip="10.0.0.1",
        deployment_id="2026-07-01 00:00:00Z",
    )


def _restarted_pod(
    *,
    restart_count: int,
    reason: str = "OOMKilled",
    exit_code: int | None = 137,
    ready: bool = True,
    phase: str = "Running",
) -> LivePod:
    return LivePod(
        phase=phase,
        ready=ready,
        node_name="srvk8s4",
        pod_ip="10.0.0.1",
        restart_count=restart_count,
        restart_reason=reason,
        restart_exit_code=exit_code,
        deployment_id=SAMPLE_DEPLOYMENT_ID,
    )


def test_create_then_ready_emits_provisioning_then_ready(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    rec, cache, _wsc, emitter = _reconciler(config, settings, metadata_store)
    write_env(metadata_store, "e-1", "pvginkel/DA", op=EnvOp.create)

    rec.reconcile("e-1")  # provisioning (no pod)
    cache.set_pod("e-1", _ready_pod())
    rec.reconcile("e-1")  # ready

    assert [e.type for e in emitter.events] == [EventType.provisioning, EventType.ready]
    assert emitter.events[-1].data.env_id == "e-1"


def test_start_reaching_ready_emits_started(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    rec, cache, _wsc, emitter = _reconciler(config, settings, metadata_store)
    write_env(metadata_store, "e-2", "pvginkel/DA", op=EnvOp.start)

    rec.reconcile("e-2")  # starting → starting event
    cache.set_pod("e-2", _ready_pod())
    rec.reconcile("e-2")  # started

    assert [e.type for e in emitter.events] == [EventType.starting, EventType.started]
    assert emitter.events[0].data.status == EnvStatus.starting


def test_stop_emits_stopped_when_pod_goes(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    rec, cache, _wsc, emitter = _reconciler(config, settings, metadata_store)
    write_env(metadata_store, "e-3", "pvginkel/DA", op=EnvOp.create)
    cache.set_pod("e-3", _ready_pod())
    rec.baseline()  # running, no emit

    metadata_store.set_op("e-3", EnvOp.stop)
    rec.reconcile("e-3")  # stopping (pod still present) → stopping event
    cache.set_pod("e-3", None)
    rec.reconcile("e-3")  # stopped

    assert [e.type for e in emitter.events] == [EventType.stopping, EventType.stopped]
    assert emitter.events[0].data.status == EnvStatus.stopping


def test_delete_emits_one_deleting_on_entry(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    rec, cache, _wsc, emitter = _reconciler(config, settings, metadata_store)
    write_env(metadata_store, "e-d", "pvginkel/DA", op=EnvOp.create)
    cache.set_pod("e-d", _ready_pod())
    rec.baseline()  # running, no emit

    metadata_store.set_op("e-d", EnvOp.delete)
    rec.reconcile("e-d")  # deleting (pod still present) → one deleting event
    rec.reconcile("e-d")  # unchanged deleting → no re-emit (CT-04)

    assert [e.type for e in emitter.events] == [EventType.deleting]
    assert emitter.events[0].data.status == EnvStatus.deleting


def test_recorded_error_emits_error(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    rec, _cache, _wsc, emitter = _reconciler(config, settings, metadata_store)
    write_env(metadata_store, "e-4", "pvginkel/DA", op=EnvOp.create)
    metadata_store.append_issue(
        "e-4", EnvIssue(severity=IssueSeverity.error, title="boom", time=datetime.now(UTC))
    )

    rec.reconcile("e-4")
    assert [e.type for e in emitter.events] == [EventType.error]


def test_baseline_suppresses_reemission_on_restart(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    rec, cache, _wsc, emitter = _reconciler(config, settings, metadata_store)
    write_env(metadata_store, "e-5", "pvginkel/DA", op=EnvOp.create)
    cache.set_pod("e-5", _ready_pod())

    rec.baseline()  # already running → record without emitting
    rec.reconcile("e-5")  # still running → no event

    assert emitter.events == []


def test_reconcile_dedups_same_status(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    rec, _cache, _wsc, emitter = _reconciler(config, settings, metadata_store)
    write_env(metadata_store, "e-6", "pvginkel/DA", op=EnvOp.create)

    rec.reconcile("e-6")
    rec.reconcile("e-6")  # unchanged provisioning

    assert [e.type for e in emitter.events] == [EventType.provisioning]


def test_emit_deleted_carries_envid_and_repo(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    rec, _cache, _wsc, emitter = _reconciler(config, settings, metadata_store)
    rec.emit_deleted("e-7", "pvginkel/DA", None)
    assert emitter.events[0].type == EventType.deleted
    assert emitter.events[0].data.env_id == "e-7"
    assert emitter.events[0].data.repo == "pvginkel/DA"


def test_emit_deleted_carries_threaded_name(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # slice 052: the display name is threaded in (captured before teardown wiped metadata.json),
    # so emit_deleted carries it verbatim on the payload.
    rec, _cache, _wsc, emitter = _reconciler(config, settings, metadata_store)
    rec.emit_deleted("e-7", "pvginkel/DA", "My Env")
    assert emitter.events[0].data.name == "My Env"


def test_emit_deleted_name_none_when_unset(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # slice 052: an env with no display name threads None — never the empty string.
    rec, _cache, _wsc, emitter = _reconciler(config, settings, metadata_store)
    rec.emit_deleted("e-7", "pvginkel/DA", None)
    assert emitter.events[0].data.name is None


# --- environment.restarted trigger (slice 007, CT-09/CT-10, V19, NEW-1) ----------------


def test_clean_running_env_emits_no_restarted(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    rec, cache, _wsc, emitter = _reconciler(config, settings, metadata_store)
    write_env(metadata_store, "r-1", "pvginkel/DA", op=EnvOp.create)
    cache.set_pod("r-1", _ready_pod())

    rec.reconcile("r-1")  # ready (first sight: seeds clean fingerprint)
    rec.reconcile("r-1")  # unchanged

    assert EventType.restarted not in [e.type for e in emitter.events]


def test_new_involuntary_restart_emits_one_restarted(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    rec, cache, _wsc, emitter = _reconciler(config, settings, metadata_store)
    write_env(metadata_store, "r-2", "pvginkel/DA", op=EnvOp.create)
    cache.set_pod("r-2", _ready_pod())
    rec.baseline()  # running, clean → baseline fingerprint, no emit

    cache.set_pod("r-2", _restarted_pod(restart_count=1))
    rec.reconcile("r-2")

    restarted = [e for e in emitter.events if e.type == EventType.restarted]
    assert len(restarted) == 1
    env = restarted[0].data
    assert env.env_id == "r-2"
    assert env.status == EnvStatus.running
    # the restart reason rides the event payload on the pod block, beside the plain count — the
    # channel files nothing for a restart (#349), so the envelope is its only carrier
    assert env.pod is not None and env.pod.restart_count == 1
    assert (env.pod.restart_reason, env.pod.restart_exit_code) == ("OOMKilled", 137)
    assert env.issues == []


def test_repeat_reconcile_of_same_restart_does_not_reemit(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    rec, cache, _wsc, emitter = _reconciler(config, settings, metadata_store)
    write_env(metadata_store, "r-3", "pvginkel/DA", op=EnvOp.create)
    cache.set_pod("r-3", _ready_pod())
    rec.baseline()

    cache.set_pod("r-3", _restarted_pod(restart_count=1))
    rec.reconcile("r-3")  # emits once
    rec.reconcile("r-3")  # same state → no re-emit
    rec.reconcile("r-3")

    assert [e.type for e in emitter.events].count(EventType.restarted) == 1


def test_baseline_suppresses_preexisting_restart(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    rec, cache, _wsc, emitter = _reconciler(config, settings, metadata_store)
    write_env(metadata_store, "r-4", "pvginkel/DA", op=EnvOp.create)
    # A prior involuntary termination is already present at controller startup.
    cache.set_pod("r-4", _restarted_pod(restart_count=2))
    rec.baseline()  # seeds the CURRENT fingerprint → equal on first reconcile

    rec.reconcile("r-4")  # same fingerprint → no emit (V19)
    assert EventType.restarted not in [e.type for e in emitter.events]

    # Only a NEW restart after baseline (a fingerprint advance) fires.
    cache.set_pod("r-4", _restarted_pod(restart_count=3))
    rec.reconcile("r-4")
    assert [e.type for e in emitter.events].count(EventType.restarted) == 1


def test_resync_replay_neither_reemits_nor_suppresses(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    rec, cache, _wsc, emitter = _reconciler(config, settings, metadata_store)
    write_env(metadata_store, "r-5", "pvginkel/DA", op=EnvOp.create)
    cache.set_pod("r-5", _ready_pod())
    rec.baseline()

    cache.set_pod("r-5", _restarted_pod(restart_count=1))
    rec.reconcile("r-5")  # the real restart → one emit

    # A resync replays on_change for all cached env-ids over the unchanged state.
    rec.reconcile("r-5")
    rec.reconcile("r-5")
    assert [e.type for e in emitter.events].count(EventType.restarted) == 1


def test_running_restart_emits_restarted_without_status_transition(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    rec, cache, _wsc, emitter = _reconciler(config, settings, metadata_store)
    write_env(metadata_store, "r-6", "pvginkel/DA", op=EnvOp.create)
    cache.set_pod("r-6", _ready_pod())
    rec.baseline()  # running

    cache.set_pod("r-6", _restarted_pod(restart_count=1))  # still running → running
    rec.reconcile("r-6")

    types = [e.type for e in emitter.events]
    assert EventType.restarted in types
    # No spurious ready/started/error — the status machine saw no change (BND-01).
    assert EventType.ready not in types
    assert EventType.started not in types
    assert EventType.error not in types


def test_evicted_pod_emits_error_not_restarted(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    rec, cache, _wsc, emitter = _reconciler(config, settings, metadata_store)
    write_env(metadata_store, "r-7", "pvginkel/DA", op=EnvOp.create)
    cache.set_pod("r-7", _ready_pod())
    rec.baseline()  # running

    # phase=Failed so derive_status → error; carries an Evicted reason on PodInfo (m-4).
    cache.set_pod(
        "r-7",
        _restarted_pod(
            restart_count=1, reason="Evicted", exit_code=None, ready=False, phase="Failed"
        ),
    )
    rec.reconcile("r-7")

    types = [e.type for e in emitter.events]
    assert EventType.error in types  # status machine fires error
    assert EventType.restarted not in types  # status != running


def test_crashloop_never_ready_does_not_emit_restarted(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    rec, cache, _wsc, emitter = _reconciler(config, settings, metadata_store)
    write_env(metadata_store, "r-8", "pvginkel/DA", op=EnvOp.create)

    cache.set_pod(
        "r-8",
        _restarted_pod(restart_count=3, reason="CrashLoopBackOff", exit_code=None, ready=False),
    )
    rec.reconcile("r-8")  # provisioning (not running)
    rec.reconcile("r-8")

    assert EventType.restarted not in [e.type for e in emitter.events]


def test_first_sight_seeds_then_subsequent_advance_emits(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # A post-startup brand-new env, never in baseline()'s store.list().
    rec, cache, _wsc, emitter = _reconciler(config, settings, metadata_store)
    write_env(metadata_store, "r-9", "pvginkel/DA", op=EnvOp.create)
    # First reconcile already running and already carrying a reason (env arrived this way).
    cache.set_pod("r-9", _restarted_pod(restart_count=1))
    rec.reconcile("r-9")  # first sight → seed, no emit

    assert EventType.restarted not in [e.type for e in emitter.events]

    # A subsequent genuine advance the controller now witnesses → emits exactly once.
    cache.set_pod("r-9", _restarted_pod(restart_count=2))
    rec.reconcile("r-9")
    assert [e.type for e in emitter.events].count(EventType.restarted) == 1


def test_recover_through_not_ready_emits_exactly_once(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    rec, cache, _wsc, emitter = _reconciler(config, settings, metadata_store)
    write_env(metadata_store, "r-10", "pvginkel/DA", op=EnvOp.create)
    cache.set_pod("r-10", _ready_pod())
    rec.baseline()  # running, clean fingerprint

    # The container OOMKills and is observed NOT-READY first: fingerprint advances but the
    # status is provisioning, so it cannot emit — and _last_restart must NOT be consumed.
    cache.set_pod("r-10", _restarted_pod(restart_count=1, ready=False, phase="Running"))
    rec.reconcile("r-10")
    assert EventType.restarted not in [e.type for e in emitter.events]

    # The pod recovers to running with the SAME advanced fingerprint → fire exactly once.
    cache.set_pod("r-10", _restarted_pod(restart_count=1, ready=True))
    rec.reconcile("r-10")
    assert [e.type for e in emitter.events].count(EventType.restarted) == 1

    # A further reconcile of the recovered state does not re-emit.
    rec.reconcile("r-10")
    assert [e.type for e in emitter.events].count(EventType.restarted) == 1


def test_emit_agent_notification_emits_one_verbatim_envelope(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    rec, cache, _wsc, emitter = _reconciler(config, settings, metadata_store)
    write_env(metadata_store, "e-8", "pvginkel/DA", op=EnvOp.create)
    cache.set_pod("e-8", _ready_pod())
    rec.baseline()  # seed a non-empty _last

    rec.emit_agent_notification("e-8", "hello <b>world</b>")

    assert len(emitter.events) == 1
    event = emitter.events[0]
    assert event.type == EventType.agent_notification
    assert event.env_id == "e-8"
    assert event.id  # a uuid was assigned
    assert event.time.tzinfo is not None  # UTC-aware
    assert event.data.env_id == "e-8"
    assert event.data.message == "hello <b>world</b>"  # verbatim, markup preserved
    assert event.data.name is None  # slice 052: None when the env has no display name


def test_emit_agent_notification_carries_display_name(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # slice 052: the display name is resolved from the durable record at notification time (the
    # env still exists) and carried on the payload.
    rec, cache, _wsc, emitter = _reconciler(config, settings, metadata_store)
    write_env(metadata_store, "e-named", "pvginkel/DA", op=EnvOp.create)
    metadata_store.set_name("e-named", "My Env")
    cache.set_pod("e-named", _ready_pod())
    rec.baseline()

    rec.emit_agent_notification("e-named", "ping")

    assert emitter.events[0].data.name == "My Env"


def test_emit_agent_notification_name_none_when_record_absent(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # slice 052: when the durable record can't be read (no metadata.json), the name resolves to
    # None — the notification still emits.
    rec, _cache, _wsc, emitter = _reconciler(config, settings, metadata_store)
    rec.emit_agent_notification("e-missing", "ping")
    assert emitter.events[0].data.name is None
    assert emitter.events[0].data.message == "ping"


def test_emit_agent_notification_does_not_perturb_last(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    rec, cache, _wsc, _emitter = _reconciler(config, settings, metadata_store)
    write_env(metadata_store, "e-9", "pvginkel/DA", op=EnvOp.create)
    cache.set_pod("e-9", _ready_pod())
    rec.baseline()

    before = dict(rec._last)
    rec.emit_agent_notification("e-9", "ping")
    assert rec._last == before  # a notification is not a status transition


# --- detail-re-render trigger (D166) — the setup member (slice 031, #75/D097) ----------


def _write_setup(wsc: WorkerStatusCache, env_id: str, setup: dict[str, Any] | None) -> None:
    """Seed the in-memory worker-status cache entry with a given setup blob (or none), so a
    subsequent reconcile re-reads the advanced setup line during projection (slice 044 — the
    setup line is now presence-derived from the cache, not the old on-disk worker-status.json)."""
    seed_worker_status(wsc, env_id, session_state="running", setup=setup)


def _setup(overall: str, *steps: tuple[str, str]) -> dict[str, Any]:
    return {
        "overall": overall,
        "steps": [
            {"name": name, "command": f"run {name}", "status": status} for name, status in steps
        ],
    }


def test_setup_advance_on_running_env_emits_updated(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # TS-02-01: a running env whose setup advances (status unchanged) emits exactly one detail
    # re-render, typed environment.updated (R3 — the snapshot type, never a borrowed lifecycle
    # word), carrying the advanced setup.
    rec, cache, wsc, emitter = _reconciler(config, settings, metadata_store)
    write_env(metadata_store, "s-1", "pvginkel/DA", op=EnvOp.create)
    _write_setup(wsc, "s-1", _setup("running", ("a", "running")))
    cache.set_pod("s-1", _ready_pod())

    rec.reconcile("s-1")  # ready pod → status running → first-sight emits ready
    assert [e.type for e in emitter.events] == [EventType.ready]
    baseline = len(emitter.events)

    _write_setup(wsc, "s-1", _setup("running", ("a", "succeeded"), ("b", "running")))
    rec.reconcile("s-1")  # status still running, setup advanced → one environment.updated
    new = emitter.events[baseline:]
    assert [e.type for e in new] == [EventType.updated]
    assert new[0].data.setup is not None
    assert [s.name for s in new[0].data.setup.steps] == ["a", "b"]


def test_setup_reaching_terminal_emits_again(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # TS-02-02: the setup reaches a terminal overall=succeeded → one more env-update carrying it.
    rec, cache, wsc, emitter = _reconciler(config, settings, metadata_store)
    write_env(metadata_store, "s-2", "pvginkel/DA", op=EnvOp.create)
    _write_setup(wsc, "s-2", _setup("running", ("a", "running")))
    cache.set_pod("s-2", _ready_pod())
    rec.reconcile("s-2")
    baseline = len(emitter.events)

    _write_setup(wsc, "s-2", _setup("succeeded", ("a", "succeeded")))
    rec.reconcile("s-2")
    new = emitter.events[baseline:]
    assert len(new) == 1
    assert new[0].type == EventType.updated
    assert new[0].data.setup is not None
    assert new[0].data.setup.overall.value == "succeeded"


def test_setup_advance_on_resumed_env_emits_updated_not_started(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # R3: a detail re-render never borrows the lifecycle word — a start-op (resume) env's
    # setup-driven emit is typed environment.updated; _event_for keeps the resume word for the
    # status transition itself.
    rec, cache, wsc, emitter = _reconciler(config, settings, metadata_store)
    write_env(metadata_store, "s-3", "pvginkel/DA", op=EnvOp.start)
    _write_setup(wsc, "s-3", _setup("running", ("a", "running")))
    cache.set_pod("s-3", _ready_pod())
    rec.reconcile("s-3")  # first sight, ready pod → the transition carries the resume word
    assert [e.type for e in emitter.events] == [EventType.started]
    baseline = len(emitter.events)

    _write_setup(wsc, "s-3", _setup("succeeded", ("a", "succeeded")))
    rec.reconcile("s-3")
    new = emitter.events[baseline:]
    assert [e.type for e in new] == [EventType.updated]


def test_unchanged_setup_does_not_re_emit(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # TS-02-04: a poke + a resync replay with no setup transition emit nothing (change-gated).
    rec, cache, wsc, emitter = _reconciler(config, settings, metadata_store)
    write_env(metadata_store, "s-4", "pvginkel/DA", op=EnvOp.create)
    _write_setup(wsc, "s-4", _setup("succeeded", ("a", "succeeded")))
    cache.set_pod("s-4", _ready_pod())
    rec.reconcile("s-4")  # ready, with setup
    baseline = len(emitter.events)

    rec.reconcile("s-4")  # status-changed poke, identical setup → no emit
    rec.reconcile("s-4")  # watch resync, identical setup → no emit
    assert emitter.events[baseline:] == []


def test_baseline_seeds_setup_without_emitting(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # TS-02-05: baseline() seeds the tracked setup without emitting; a steady-state running env
    # with an unchanged terminal setup is never spuriously re-rendered.
    rec, cache, wsc, emitter = _reconciler(config, settings, metadata_store)
    write_env(metadata_store, "s-5", "pvginkel/DA", op=EnvOp.create)
    _write_setup(wsc, "s-5", _setup("succeeded", ("a", "succeeded")))
    cache.set_pod("s-5", _ready_pod())

    rec.baseline()  # records status + setup, no emit
    rec.reconcile("s-5")  # same status, same setup → silent
    assert emitter.events == []


def test_status_transition_setup_flip_emits_one_event_and_stays_quiet(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # TS-05-06 (CT-06): on a reconcile where the status changes (running→stopping) AND the
    # worker-status cache entry is EVICTED (modelling chokepoint-A pod-gone eviction), the
    # projected setup flips to None *because the entry is gone* (presence-derivation, the
    # terminal behaviour CT-05 pins) — NOT because of the deleted _SETUP_SUPPRESSED_STATUSES.
    # Exactly ONE event fires (the status event, carrying setup=None); the within-pass dedup
    # advances the baseline so the next stopping reconcile is silent.
    rec, cache, wsc, emitter = _reconciler(config, settings, metadata_store)
    write_env(metadata_store, "s-6", "pvginkel/DA", op=EnvOp.create)
    _write_setup(wsc, "s-6", _setup("succeeded", ("a", "succeeded")))
    cache.set_pod("s-6", _ready_pod())
    rec.baseline()  # running, setup S1 → seeded, no emit

    metadata_store.set_op("s-6", EnvOp.stop)  # → stopping (pod still present)
    wsc.pop("s-6")  # chokepoint-A eviction: the worker-status entry is gone
    rec.reconcile("s-6")
    transition = emitter.events
    assert [e.type for e in transition] == [EventType.stopping]
    assert transition[0].data.setup is None  # presence-derived: the entry is gone

    # The next stopping reconcile (setup still None, status still stopping) is silent.
    rec.reconcile("s-6")
    assert [e.type for e in emitter.events] == [EventType.stopping]


def test_env_none_drops_tracked_detail(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # The tracked detail entry is dropped when the env disappears, alongside _last/_last_restart.
    rec, cache, wsc, _emitter = _reconciler(config, settings, metadata_store)
    write_env(metadata_store, "s-7", "pvginkel/DA", op=EnvOp.create)
    _write_setup(wsc, "s-7", _setup("running", ("a", "running")))
    cache.set_pod("s-7", _ready_pod())
    rec.reconcile("s-7")
    assert "s-7" in rec._last_detail

    metadata_store.metadata_path("s-7").unlink()  # the env disappears → store.get is None
    rec.reconcile("s-7")  # env is None now
    assert "s-7" not in rec._last_detail
    assert "s-7" not in rec._last
    assert "s-7" not in rec._last_restart


# --- detail-re-render trigger (D166) — the status_reason member (slice 044, #13) -------


def _pulling_pod(image: str | None = "registry:5000/foo:latest") -> LivePod:
    """A not-ready, pull-waiting pod → derived provisioning, curated status_reason
    'Downloading <image>' / 'Image pull failed: <image>' / 'Starting pod'."""
    return LivePod(phase="Pending", ready=False, waiting_reason="Pulling", waiting_image=image)


def test_status_reason_change_emits_exactly_one_rerender(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # TS-05-01: a provisioning env whose curated status_reason advances (Downloading X → Image
    # pull failed: X) with the derived status unchanged emits exactly one re-render per distinct
    # reason; each envelope is the full Environment.
    rec, cache, _wsc, emitter = _reconciler(config, settings, metadata_store)
    write_env(metadata_store, "sr-1", "pvginkel/DA", op=EnvOp.create)
    cache.set_pod("sr-1", _pulling_pod("registry:5000/foo:latest"))
    rec.reconcile("sr-1")  # provisioning, first sight → one provisioning event (seeds reason)
    baseline = len(emitter.events)

    # status_reason advances (still provisioning) → exactly one re-render carrying the new reason.
    cache.set_pod(
        "sr-1",
        LivePod(
            phase="Pending",
            ready=False,
            waiting_reason="ImagePullBackOff",
            waiting_image="registry:5000/foo:latest",
        ),
    )
    rec.reconcile("sr-1")
    new = emitter.events[baseline:]
    assert len(new) == 1
    assert new[0].type == EventType.updated
    assert new[0].data.status == EnvStatus.provisioning
    assert new[0].data.status_reason == "Image pull failed: registry:5000/foo:latest"


def test_no_status_reason_change_emits_nothing(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # TS-05-02: an env whose status_reason, status, and setup are all unchanged stays quiet.
    rec, cache, _wsc, emitter = _reconciler(config, settings, metadata_store)
    write_env(metadata_store, "sr-2", "pvginkel/DA", op=EnvOp.create)
    cache.set_pod("sr-2", _pulling_pod())
    rec.reconcile("sr-2")  # provisioning + reason seeded
    baseline = len(emitter.events)

    rec.reconcile("sr-2")  # identical reason/status/setup → no emit
    rec.reconcile("sr-2")  # a resync replay → still nothing
    assert emitter.events[baseline:] == []


def test_status_reason_deduped_within_pass_against_transition(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # TS-05-03 (transition half): a pass where the status transitions AND the status_reason
    # changes fires exactly ONE event (the transition envelope already carries the fresh
    # status_reason); _last_detail is advanced so the next reconcile is quiet.
    rec, cache, _wsc, emitter = _reconciler(config, settings, metadata_store)
    write_env(metadata_store, "sr-3", "pvginkel/DA", op=EnvOp.create)
    cache.set_pod("sr-3", _pulling_pod())
    rec.reconcile("sr-3")  # provisioning, reason "Downloading ..." seeded
    baseline = len(emitter.events)

    # Pod becomes ready → status transitions provisioning→running AND status_reason flips to None.
    cache.set_pod("sr-3", _ready_pod())
    rec.reconcile("sr-3")
    new = emitter.events[baseline:]
    assert len(new) == 1  # exactly one event (the transition), not two
    assert new[0].data.status == EnvStatus.running
    assert new[0].data.status_reason is None

    rec.reconcile("sr-3")  # the advanced reason baseline keeps the next reconcile quiet
    assert emitter.events[baseline:] == new


def test_setup_and_status_reason_change_on_one_pass_emit_one_updated(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # Setup and status_reason are members of ONE tracked tuple (D166): both changing on one pass
    # with no status change is a single tracked-value change → exactly one environment.updated
    # carrying both fresh values. A still-provisioning, pull-waiting env keeps
    # status == provisioning across both changes, so no transition can be what suppresses here.
    rec, cache, wsc, emitter = _reconciler(config, settings, metadata_store)
    write_env(metadata_store, "sr-4", "pvginkel/DA", op=EnvOp.create)
    _write_setup(wsc, "sr-4", _setup("running", ("a", "running")))
    cache.set_pod("sr-4", _pulling_pod("registry:5000/foo:latest"))
    rec.reconcile("sr-4")  # provisioning, reason "Downloading foo", setup S1 → one event seeds all
    baseline = len(emitter.events)

    # Advance BOTH the pull image (→ status_reason) AND the setup in one pass; status stays
    # provisioning (the pod is still not ready), so there is no transition — both changed
    # members land in the same tuple comparison, one emit.
    _write_setup(wsc, "sr-4", _setup("running", ("a", "succeeded"), ("b", "running")))
    cache.set_pod("sr-4", _pulling_pod("registry:5000/bar:2.0"))
    rec.reconcile("sr-4")
    new = emitter.events[baseline:]
    assert len(new) == 1  # exactly one event — one comparison, not two triggers
    assert new[0].type == EventType.updated
    assert new[0].data.status == EnvStatus.provisioning
    assert new[0].data.status_reason == "Downloading registry:5000/bar:2.0"
    assert new[0].data.setup is not None
    assert [s.name for s in new[0].data.setup.steps] == ["a", "b"]

    rec.reconcile("sr-4")  # the advanced tuple keeps the next reconcile quiet
    assert emitter.events[baseline:] == new


def test_setup_running_flip_alone_emits_one_updated(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # 164 CT-P1-05: the worker's finality claim landing moves the projected setup-running flag with
    # the setup blob held IDENTICAL across the two passes, so the flag alone is what fires the
    # envelope — and the envelope carries it, which is what a VS Code window reads.
    rec, cache, wsc, emitter = _reconciler(config, settings, metadata_store)
    write_env(metadata_store, "s-run", "pvginkel/DA", op=EnvOp.create)
    blob = _setup("succeeded", ("a", "succeeded"))
    seed_worker_status(wsc, "s-run", setup=blob, setup_final=False)
    cache.set_pod("s-run", _ready_pod())

    rec.reconcile("s-run")  # first sight: ready fires, the flag is seeded true on the same pass
    assert emitter.events[-1].data.setup_running is True
    baseline = len(emitter.events)

    seed_worker_status(wsc, "s-run", setup=blob, setup_final=True)
    rec.reconcile("s-run")

    new = emitter.events[baseline:]
    assert [e.type for e in new] == [EventType.updated]
    assert new[0].data.setup == emitter.events[baseline - 1].data.setup
    assert new[0].data.setup_running is False

    rec.reconcile("s-run")  # the advanced tuple keeps the next reconcile quiet
    assert emitter.events[baseline:] == new


def test_setup_running_is_a_tracked_member_in_its_own_right(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # What the test above cannot pin: that the tuple's `setup` member is not standing in for the
    # flag. A projected env-detail field outside the tracked tuple reaches no consumer at all
    # (D166), and the flag moves on cache-entry arrival — a pass on which the blob is still None.
    rec, cache, _wsc, emitter = _reconciler(config, settings, metadata_store)
    write_env(metadata_store, "s-run-b", "pvginkel/DA", op=EnvOp.create)
    cache.set_pod("s-run-b", _ready_pod())
    rec.reconcile("s-run-b")

    env = emitter.events[-1].data
    assert env.setup is None and env.setup_running is False
    flipped = env.model_copy(update={"setup_running": True})
    assert flipped.setup == env.setup  # the neighbouring member did NOT move with it
    assert _detail_for(flipped) != _detail_for(env)


def test_status_reason_seeded_silently_on_baseline_and_first_sight(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # TS-05-04: baseline() and first-sight reconcile seed the tracked detail WITHOUT emitting a
    # spurious re-announce of an already-present reason.
    rec, cache, _wsc, emitter = _reconciler(config, settings, metadata_store)
    write_env(metadata_store, "sr-5", "pvginkel/DA", op=EnvOp.create)
    cache.set_pod("sr-5", _pulling_pod())

    rec.baseline()  # provisioning + reason "Downloading ..." → seeded, no emit
    assert "sr-5" in rec._last_detail
    # status_reason is the third member of the tracked tuple (setup, setup_running, ...).
    assert rec._last_detail["sr-5"][2] == "Downloading registry:5000/foo:latest"
    assert emitter.events == []

    rec.reconcile("sr-5")  # same status + same reason → still silent
    assert emitter.events == []


def test_first_sight_seeds_status_reason_without_emitting(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # TS-05-04 first-sight half: a brand-new env (never baselined) whose first reconcile already
    # carries a status_reason seeds it; only a SUBSEQUENT change emits.
    rec, cache, _wsc, emitter = _reconciler(config, settings, metadata_store)
    write_env(metadata_store, "sr-6", "pvginkel/DA", op=EnvOp.create)
    cache.set_pod("sr-6", _pulling_pod("registry:5000/foo:latest"))
    rec.reconcile("sr-6")  # first sight: provisioning event fires; reason seeded on the same pass
    baseline = len(emitter.events)
    assert rec._last_detail["sr-6"][2] == "Downloading registry:5000/foo:latest"

    # A subsequent reason change (status unchanged) now emits exactly once.
    cache.set_pod(
        "sr-6",
        LivePod(
            phase="Pending",
            ready=False,
            waiting_reason="ImagePullBackOff",
            waiting_image="registry:5000/foo:latest",
        ),
    )
    rec.reconcile("sr-6")
    new = emitter.events[baseline:]
    assert len(new) == 1
    assert new[0].data.status_reason == "Image pull failed: registry:5000/foo:latest"


def test_detail_cleared_on_delete_and_env_none(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # TS-05-05: _last_detail pops the env's entry on emit_deleted AND on the env-None cleanup
    # path, alongside _last/_last_restart.
    rec, cache, _wsc, _emitter = _reconciler(config, settings, metadata_store)
    write_env(metadata_store, "sr-7", "pvginkel/DA", op=EnvOp.create)
    cache.set_pod("sr-7", _pulling_pod())
    rec.reconcile("sr-7")
    assert "sr-7" in rec._last_detail

    rec.emit_deleted("sr-7", "pvginkel/DA", None)
    assert "sr-7" not in rec._last_detail

    # env-None cleanup path drops it too.
    write_env(metadata_store, "sr-8", "pvginkel/DA", op=EnvOp.create)
    cache.set_pod("sr-8", _pulling_pod())
    rec.reconcile("sr-8")
    assert "sr-8" in rec._last_detail
    metadata_store.metadata_path("sr-8").unlink()  # store.get → None
    rec.reconcile("sr-8")
    assert "sr-8" not in rec._last_detail
    assert "sr-8" not in rec._last
    assert "sr-8" not in rec._last_restart


# --- detail-re-render trigger (D166) — tunnel / session / issues / cleanup_pending -----
# The members slice 101 (#233) enrols in the one comparison. Fixtures: `seed_worker_status`
# covers the worker-derived members; `issues` arrives via the public `append_issue` or a
# restarted pod; `cleanup_pending` is projected, never stored — the shadowed-copy helper below
# is how a test flips it (mirrors test_store).


_SHARED_REPO = {"url": "https://github.com/netide/Thing.git", "path": "libs/thing", "shared": True}


def _manifest_sharing_thing() -> dict[str, Any]:
    return {**SAMPLE_MANIFEST, "repos": [_SHARED_REPO]}


def _leave_shadowed_copy(metadata_store: MetadataStore, env_id: str) -> None:
    """Leave the on-disk dead weight the detector reports as a `shadowed` copy: a leftover
    ``work/<path>/.git`` for a repo the env's manifest marks `shared` (dead_weight.py)."""
    (metadata_store.env_dir(env_id) / "work" / "libs" / "thing" / ".git").mkdir(parents=True)


def test_tunnel_state_change_emits_one_updated(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # R1's regression test (#233): the tunnel comes up on an otherwise-unchanged running env →
    # exactly one envelope, typed environment.updated, carrying the fresh tunnel state.
    rec, cache, wsc, emitter = _reconciler(config, settings, metadata_store)
    write_env(metadata_store, "t-1", "pvginkel/DA", op=EnvOp.create)
    seed_worker_status(wsc, "t-1", tunnel_state="inactive")
    cache.set_pod("t-1", _ready_pod())
    rec.reconcile("t-1")  # first sight → ready; the detail tuple is seeded on the same pass
    baseline = len(emitter.events)

    seed_worker_status(wsc, "t-1", tunnel_state="starting")
    rec.reconcile("t-1")
    new = emitter.events[baseline:]
    assert [e.type for e in new] == [EventType.updated]
    assert new[0].data.capabilities.code_tunnel.state == TunnelState.starting


def test_tunnel_url_change_emits_one_updated(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # The url can arrive while the state is already active; the projected url flipping
    # None → the stable tunnel_open_url link alone must re-render.
    rec, cache, wsc, emitter = _reconciler(config, settings, metadata_store)
    write_env(metadata_store, "t-2", "pvginkel/DA", op=EnvOp.create)
    seed_worker_status(wsc, "t-2", tunnel_state="active", tunnel_url=None)
    cache.set_pod("t-2", _ready_pod())
    rec.reconcile("t-2")
    baseline = len(emitter.events)

    seed_worker_status(wsc, "t-2", tunnel_state="active", tunnel_url="http://127.0.0.1:31545/")
    rec.reconcile("t-2")
    new = emitter.events[baseline:]
    assert [e.type for e in new] == [EventType.updated]
    assert new[0].data.capabilities.code_tunnel.url == config.tunnel_open_url("t-2")


def _sshd_reconciler(settings: Settings, meta: MetadataStore):
    # A deployment WITH the transport, so the sshd warning producer is live rather than switched
    # off — the flap test below is only worth anything against a producer that can fire.
    config = ControllerConfig.model_validate({**SAMPLE_CONFIG, "sshd": SSHD_CONFIG_BLOCK})
    return _reconciler(config, settings, meta)


def _aged_pod() -> LivePod:
    # Past the transport warnings' bring-up grace, so the entries under test are derivable.
    return LivePod(
        phase="Running",
        ready=True,
        node_name="srvk8s4",
        pod_ip="10.0.0.1",
        deployment_id=SAMPLE_DEPLOYMENT_ID,
        started_at=datetime.now(UTC) - timedelta(minutes=30),
    )


def test_sshd_coming_up_emits_one_updated(
    settings: Settings, metadata_store: MetadataStore
) -> None:
    # The transport comes up on an otherwise-unchanged running env → exactly one envelope carrying
    # the ssh/open link, which is what puts the Open control on the card.
    rec, cache, wsc, emitter = _sshd_reconciler(settings, metadata_store)
    write_env(metadata_store, "s-1", "pvginkel/DA", op=EnvOp.create)
    seed_worker_status(wsc, "s-1", sshd_state="starting")
    cache.set_pod("s-1", _aged_pod())
    rec.reconcile("s-1")
    baseline = len(emitter.events)

    seed_worker_status(
        wsc,
        "s-1",
        sshd_state="running",
        sshd_url="vscode://vscode-remote/ssh-remote+ubuntu@h/w",
        sshd_certificate_not_after=datetime.now(UTC) + timedelta(hours=168),
    )
    rec.reconcile("s-1")
    new = emitter.events[baseline:]
    assert [e.type for e in new] == [EventType.updated]
    assert new[0].data.capabilities.sshd.url.endswith("/environments/s-1/ssh/open")


def test_a_restarting_sshd_does_not_re_render_the_card(
    settings: Settings, metadata_store: MetadataStore
) -> None:
    # The reason the tracked member is the sshd URL and not its state: a crashing sshd alternates
    # `failed` and `starting` for as long as its supervisor keeps restarting it, and neither the
    # card's Open control nor its warning moves with that — so the whole backoff cycle emits
    # nothing.
    rec, cache, wsc, emitter = _sshd_reconciler(settings, metadata_store)
    write_env(metadata_store, "s-2", "pvginkel/DA", op=EnvOp.create)
    seed_worker_status(wsc, "s-2", sshd_state="failed")
    cache.set_pod("s-2", _aged_pod())
    rec.reconcile("s-2")
    baseline = len(emitter.events)

    for state in ("starting", "failed", "starting"):
        seed_worker_status(wsc, "s-2", sshd_state=state)
        rec.reconcile("s-2")
    assert emitter.events[baseline:] == []


def test_session_state_change_emits_one_updated(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # Session-state coverage rides the collapse (the operator-approved widening beside R1).
    rec, cache, wsc, emitter = _reconciler(config, settings, metadata_store)
    write_env(metadata_store, "t-3", "pvginkel/DA", op=EnvOp.create)
    seed_worker_status(wsc, "t-3", session_state="running")
    cache.set_pod("t-3", _ready_pod())
    rec.reconcile("t-3")
    baseline = len(emitter.events)

    seed_worker_status(wsc, "t-3", session_state="stopped")
    rec.reconcile("t-3")
    new = emitter.events[baseline:]
    assert [e.type for e in new] == [EventType.updated]
    assert new[0].data.capabilities.claude_code.session_state == SessionState.stopped


def test_issues_change_alone_emits_one_updated(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # R2's regression test: a running env whose issue list gains a WARNING with nothing else
    # moving emits exactly one environment.updated. A warning never flips the derived status
    # (has_error is an error-severity question), so no transition can mask this.
    rec, cache, _wsc, emitter = _reconciler(config, settings, metadata_store)
    write_env(metadata_store, "t-4", "pvginkel/DA", op=EnvOp.create)
    cache.set_pod("t-4", _ready_pod())
    rec.reconcile("t-4")  # ready
    baseline = len(emitter.events)

    metadata_store.append_issue(
        "t-4",
        EnvIssue(
            severity=IssueSeverity.warning, title="Service degraded", detail="minio was skipped"
        ),
    )
    rec.reconcile("t-4")
    new = emitter.events[baseline:]
    assert [e.type for e in new] == [EventType.updated]
    assert new[0].data.status == EnvStatus.running
    assert [(i.severity, i.title) for i in new[0].data.issues] == [
        (IssueSeverity.warning, "Service degraded")
    ]


def test_cleanup_pending_change_alone_emits_one_updated(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # cleanup_pending is projected, never stored: it flips when the detector finds dead weight.
    # The dead-weight warning rides the same detection into `issues` on the same pass — one
    # tracked-tuple change, one envelope.
    rec, cache, _wsc, emitter = _reconciler(config, settings, metadata_store)
    write_env(metadata_store, "t-5", "netide/Repo", manifest=_manifest_sharing_thing())
    cache.set_pod("t-5", _ready_pod())
    rec.reconcile("t-5")  # running, no dead weight yet
    assert emitter.events[-1].data.cleanup_pending is False
    baseline = len(emitter.events)

    _leave_shadowed_copy(metadata_store, "t-5")
    rec.reconcile("t-5")
    new = emitter.events[baseline:]
    assert [e.type for e in new] == [EventType.updated]
    assert new[0].data.cleanup_pending is True

    rec.reconcile("t-5")  # unchanged dead weight → quiet
    assert emitter.events[baseline:] == new


def test_cleanup_pending_is_a_tracked_member_in_its_own_right(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # What the test above cannot pin. `cleanup_pending` and the dead-weight warning are co-derived
    # from ONE detection (store.py, deliberately — the flag and the prose can never disagree), so
    # every reconcile that moves the flag moves `issues` with it and the gate above stays green
    # with `cleanup_pending` dropped from the tracked tuple altogether. Flipping the field ALONE is
    # only possible on a projected env, and that is what makes the membership a test's claim
    # rather than a reader's.
    rec, cache, _wsc, emitter = _reconciler(config, settings, metadata_store)
    write_env(metadata_store, "t-5b", "netide/Repo", manifest=_manifest_sharing_thing())
    cache.set_pod("t-5b", _ready_pod())
    rec.reconcile("t-5b")

    env = emitter.events[-1].data
    assert env.cleanup_pending is False
    flipped = env.model_copy(update={"cleanup_pending": True})
    assert flipped.issues == env.issues  # the co-derived member did NOT move with it
    assert _detail_for(flipped) != _detail_for(env)


def test_entering_recovery_mode_emits_one_updated_carrying_the_mode(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # The mode is a tracked env-detail field (D166) and rides surface ② on the same snapshot
    # surface ① returns, so a bot tracking the card learns about recovery without polling. One
    # envelope, and the payload carries the mode itself — the field consumers key their banner off.
    rec, cache, _wsc, emitter = _reconciler(config, settings, metadata_store)
    write_env(metadata_store, "t-7", "pvginkel/DA", op=EnvOp.create, manifest=SAMPLE_MANIFEST)
    cache.set_pod("t-7", _ready_pod())
    rec.reconcile("t-7")
    assert emitter.events[-1].data.mode is EnvMode.normal
    baseline = len(emitter.events)

    metadata_store.set_mode("t-7", EnvMode.recovery, "manifest is not valid YAML")
    rec.reconcile("t-7")

    new = emitter.events[baseline:]
    assert [e.type for e in new] == [EventType.updated]
    assert new[0].data.mode is EnvMode.recovery
    assert new[0].data.status == EnvStatus.running  # the pod is up; only the mode moved

    rec.reconcile("t-7")  # unchanged mode → quiet
    assert emitter.events[baseline:] == new


def test_repeat_reconcile_with_nonempty_issues_stays_quiet(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # R2's pin, and the reason the tracked-tuple comment in events.py exists: `issues` is
    # assembled prose re-derived per read, so the gate depends on an unchanged env re-deriving
    # an IDENTICAL list (live entries carry time=None, ordering is fixed — CT-34). The live
    # stale-worker entry is the sharp case: it is rebuilt on every projection.
    rec, cache, _wsc, emitter = _reconciler(config, settings, metadata_store)
    write_env(metadata_store, "t-6", "pvginkel/DA", op=EnvOp.create)
    metadata_store.append_issue(
        "t-6", EnvIssue(severity=IssueSeverity.warning, title="Service degraded")
    )
    cache.set_pod("t-6", _stale_worker_pod())  # + the live stale-worker warning
    rec.baseline()  # running; issues non-empty (one stored + one live entry); no emit

    rec.reconcile("t-6")
    rec.reconcile("t-6")
    assert emitter.events == []


def test_unchanged_tunnel_and_session_do_not_re_emit(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # A poke + a resync replay over an identical /status document emit nothing (change-gated).
    rec, cache, wsc, emitter = _reconciler(config, settings, metadata_store)
    write_env(metadata_store, "t-7", "pvginkel/DA", op=EnvOp.create)
    seed_worker_status(
        wsc, "t-7", session_state="running", tunnel_state="active", tunnel_url="http://tunnel/"
    )
    cache.set_pod("t-7", _ready_pod())
    rec.reconcile("t-7")  # ready
    baseline = len(emitter.events)

    rec.reconcile("t-7")  # status-changed poke, identical detail → no emit
    rec.reconcile("t-7")  # watch resync → no emit
    assert emitter.events[baseline:] == []


def test_baseline_seeds_tunnel_and_session_without_emitting(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # baseline() seeds the whole tuple without emitting — a controller restart must not
    # re-announce every running env whose tunnel is up.
    rec, cache, wsc, emitter = _reconciler(config, settings, metadata_store)
    write_env(metadata_store, "t-8", "pvginkel/DA", op=EnvOp.create)
    seed_worker_status(
        wsc, "t-8", session_state="running", tunnel_state="active", tunnel_url="http://tunnel/"
    )
    cache.set_pod("t-8", _ready_pod())

    rec.baseline()
    rec.reconcile("t-8")  # same status, same detail → silent
    assert emitter.events == []


def test_first_sight_seeds_tunnel_then_subsequent_change_emits(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # A brand-new env first observed with the tunnel already up emits its status event only —
    # first sight is the env's own baseline; a SUBSEQUENT tunnel change emits exactly once.
    rec, cache, wsc, emitter = _reconciler(config, settings, metadata_store)
    write_env(metadata_store, "t-9", "pvginkel/DA", op=EnvOp.create)
    seed_worker_status(wsc, "t-9", tunnel_state="active", tunnel_url="http://tunnel/")
    cache.set_pod("t-9", _ready_pod())
    rec.reconcile("t-9")
    assert [e.type for e in emitter.events] == [EventType.ready]  # no extra updated
    baseline = len(emitter.events)

    seed_worker_status(wsc, "t-9", tunnel_state="inactive", tunnel_url=None)  # tunnel drops
    rec.reconcile("t-9")
    new = emitter.events[baseline:]
    assert [e.type for e in new] == [EventType.updated]


def test_stop_eviction_emits_one_transition_envelope(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # Stopping changes the status AND the worker-derived detail at once (the cache entry is
    # evicted, so tunnel falls back to inactive/no-url and session state to None): exactly one
    # envelope — the typed transition — and the next reconcile is quiet.
    rec, cache, wsc, emitter = _reconciler(config, settings, metadata_store)
    write_env(metadata_store, "t-10", "pvginkel/DA", op=EnvOp.create)
    seed_worker_status(
        wsc, "t-10", session_state="running", tunnel_state="active", tunnel_url="http://tunnel/"
    )
    cache.set_pod("t-10", _ready_pod())
    rec.baseline()

    metadata_store.set_op("t-10", EnvOp.stop)
    wsc.pop("t-10")  # chokepoint-A eviction rides the same pass
    rec.reconcile("t-10")
    assert [e.type for e in emitter.events] == [EventType.stopping]
    env = emitter.events[0].data
    assert env.capabilities.code_tunnel.state == TunnelState.inactive
    assert env.capabilities.code_tunnel.url is None
    assert env.capabilities.claude_code.session_state is None

    rec.reconcile("t-10")  # tuple advanced under the suppression → quiet
    assert [e.type for e in emitter.events] == [EventType.stopping]


def test_restart_with_detail_change_emits_only_restarted(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # The standard restart path under D166: the restart itself writes nothing into the `issues` the
    # tuple compares (#349), but a tracked field can move on the same pass — here the tunnel — and
    # the `restarted` suppressor is what keeps that from firing a second envelope. Exactly ONE
    # envelope, the typed `restarted`, so the card keeps the word the typed event exists to show;
    # the suppressed detail advance keeps the next reconcile quiet.
    rec, cache, wsc, emitter = _reconciler(config, settings, metadata_store)
    write_env(metadata_store, "t-11", "pvginkel/DA", op=EnvOp.create)
    seed_worker_status(wsc, "t-11", tunnel_state="inactive")
    cache.set_pod("t-11", _ready_pod())
    rec.baseline()

    cache.set_pod("t-11", _restarted_pod(restart_count=1))  # the fingerprint moves
    seed_worker_status(wsc, "t-11", tunnel_state="active")  # a tracked field moves on the same pass
    rec.reconcile("t-11")
    assert [e.type for e in emitter.events] == [EventType.restarted]
    # The one envelope already carries the whole fresh projection.
    assert emitter.events[0].data.capabilities.code_tunnel.state == TunnelState.active
    # …and the reason on the pod block, which is where a restart is reported now
    pod = emitter.events[0].data.pod
    assert pod is not None and (pod.restart_reason, pod.restart_exit_code) == ("OOMKilled", 137)
    assert emitter.events[0].data.issues == []

    rec.reconcile("t-11")  # tuple advanced under the suppression → quiet
    assert [e.type for e in emitter.events] == [EventType.restarted]


# --- the pushed env state's feed (slice 164) --------------------------------------------


class RecordingHub(EnvStateHub):
    """The real hub, plus the call log — the feed is what these tests assert on."""

    def __init__(self, store: EnvironmentStore) -> None:
        super().__init__(store.get)
        self.published: list[tuple[str, EnvStatus, str | None]] = []
        self.forgotten: list[str] = []

    def publish(self, env_id: str, env: Environment) -> None:
        self.published.append((env_id, env.status, env.name))
        super().publish(env_id, env)

    def forget(self, env_id: str) -> None:
        self.forgotten.append(env_id)
        super().forget(env_id)


class RecordingFleetHub(FleetStreamHub):
    """The real fleet hub, plus the call log — the feed is what these tests assert on."""

    def __init__(self, meta: MetadataStore) -> None:
        super().__init__(_cursors(meta))
        self.published: list[tuple[str, EnvStatus, str | None]] = []
        self.forgotten: list[str] = []
        self.notifications: list[tuple[str, str]] = []

    def publish(self, env_id: str, env: Environment) -> None:
        self.published.append((env_id, env.status, env.name))
        super().publish(env_id, env)

    def forget(self, env_id: str) -> None:
        self.forgotten.append(env_id)
        super().forget(env_id)

    def publish_notification(self, env_id: str, message: str) -> None:
        self.notifications.append((env_id, message))
        super().publish_notification(env_id, message)


def _reconciler_with_hub(
    config: ControllerConfig, settings: Settings, meta: MetadataStore
) -> tuple[EventReconciler, LiveCache, RecordingHub, RecordingFleetHub]:
    cache = LiveCache()
    store = make_store(config, settings, meta, cache, WorkerStatusCache())
    hub = RecordingHub(store)
    fleet = RecordingFleetHub(meta)
    return EventReconciler(store, meta, CaptureEmitter(), hub, fleet), cache, hub, fleet


def test_every_projection_the_reconciler_derives_reaches_the_state_hub(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # The stream is fed from the ONE change-detection point, and unconditionally: the hub sees the
    # projection on every reconcile, including the passes the D166 detail gate keeps quiet, so it
    # never needs a second observation of the cluster to decide what to push.
    rec, cache, hub, _fleet = _reconciler_with_hub(config, settings, metadata_store)
    write_env(metadata_store, "e-1", "pvginkel/DA", op=EnvOp.create)

    rec.reconcile("e-1")
    cache.set_pod("e-1", _ready_pod())
    rec.reconcile("e-1")
    rec.reconcile("e-1")  # nothing moved — still handed over, and the hub's own gate suppresses it

    assert [(s, n) for _e, s, n in hub.published] == [
        (EnvStatus.provisioning, None),
        (EnvStatus.running, None),
        (EnvStatus.running, None),
    ]


def test_the_baseline_gives_the_hub_a_snapshot_for_every_env(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # baseline() is emit-free for surface ② but NOT for the pushed state: a window attached before
    # the watch's first sync gets its snapshot from this pass.
    rec, cache, hub, _fleet = _reconciler_with_hub(config, settings, metadata_store)
    write_env(metadata_store, "b-1", "pvginkel/DA", op=EnvOp.create)
    write_env(metadata_store, "b-2", "pvginkel/DA", op=EnvOp.create)
    cache.set_pod("b-1", _ready_pod())

    rec.baseline()

    assert sorted(e for e, _s, _n in hub.published) == ["b-1", "b-2"]


def test_an_env_that_is_gone_is_forgotten_by_the_hub(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # Both routes out: a reconcile that can no longer project the env, and the delete emit.
    rec, _cache, hub, _fleet = _reconciler_with_hub(config, settings, metadata_store)

    rec.reconcile("gone-1")
    rec.emit_deleted("gone-2", "pvginkel/DA", None)

    assert hub.forgotten == ["gone-1", "gone-2"]
    assert hub.published == []


# --- the fleet stream's feed (slice 182) ------------------------------------------------


def test_every_projection_reaches_the_fleet_stream_as_well(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # One chokepoint, two streams: the fleet hub is handed every projection this reconciler
    # derives, for every env, so the fleet-wide stream needs no observation of its own either.
    rec, cache, _hub, fleet = _reconciler_with_hub(config, settings, metadata_store)
    write_env(metadata_store, "f-1", "pvginkel/DA", op=EnvOp.create)
    write_env(metadata_store, "f-2", "pvginkel/DA", op=EnvOp.create)

    rec.reconcile("f-1")
    cache.set_pod("f-1", _ready_pod())
    rec.reconcile("f-1")
    rec.reconcile("f-2")

    assert fleet.published == [
        ("f-1", EnvStatus.provisioning, None),
        ("f-1", EnvStatus.running, None),
        ("f-2", EnvStatus.provisioning, None),
    ]


def test_the_baseline_seeds_the_fleet_streams_change_gate(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # The fleet stream carries no connect snapshot, so what the baseline buys it is its gate: every
    # env is seeded before the socket opens (the lifespan warms the watch ahead of it), which is
    # what keeps the first post-startup reconcile of an unmoved env off the wire.
    rec, _cache, _hub, fleet = _reconciler_with_hub(config, settings, metadata_store)
    write_env(metadata_store, "g-1", "pvginkel/DA", op=EnvOp.create)
    write_env(metadata_store, "g-2", "pvginkel/DA", op=EnvOp.create)

    rec.baseline()

    assert sorted(e for e, _s, _n in fleet.published) == ["g-1", "g-2"]


def test_both_vanish_paths_reach_the_fleet_stream(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # The two ways an env leaves: a reconcile whose projection is gone, and the delete emit. Each
    # must forget the env in the fleet hub, which is what turns into the departure frame.
    rec, _cache, _hub, fleet = _reconciler_with_hub(config, settings, metadata_store)
    write_env(metadata_store, "v-1", "pvginkel/DA", op=EnvOp.create)
    write_env(metadata_store, "v-2", "pvginkel/DA", op=EnvOp.create)
    rec.reconcile("v-1")
    rec.reconcile("v-2")

    shutil.rmtree(metadata_store.env_dir("v-1"))
    rec.reconcile("v-1")
    rec.emit_deleted("v-2", "pvginkel/DA", None)

    assert fleet.forgotten == ["v-1", "v-2"]


def test_an_agent_notification_reaches_the_fleet_streams_notification_channel(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # The producer stays where it is; what changes is where its output goes. The re-emit hands the
    # message to the fleet hub verbatim — env-id and text, no display name and no projection, since
    # a client of that stream holds the env already.
    rec, cache, _hub, fleet = _reconciler_with_hub(config, settings, metadata_store)
    write_env(metadata_store, "n-1", "pvginkel/DA", op=EnvOp.create)
    metadata_store.set_name("n-1", "My Env")
    cache.set_pod("n-1", _ready_pod())
    rec.baseline()

    published = list(fleet.published)
    rec.emit_agent_notification("n-1", "hello <b>world</b>")

    assert fleet.notifications == [("n-1", "hello <b>world</b>")]
    # A notification is not a status transition: the state channel does not move for it.
    assert fleet.published == published


# --- EventEmitter (queued, retried fan-out) --------------------------------------------


def _envelope(eid: str = "evt-1") -> EventEnvelope:
    return EventEnvelope(
        id=eid,
        type=EventType.deleted,
        time=datetime.now(UTC),
        env_id="e-1",
        data=EnvironmentDeletedData(env_id="e-1", repo="pvginkel/DA"),
    )


class _Clock:
    """The emitter's ``monotonic`` + ``wait`` injection points, wired together: a backoff wait
    advances the reading by exactly the delay it was asked for, so a ladder that would take half an
    hour of wall clock runs instantly and still reaches the age limit where the code would.

    ``stop_after`` makes the Nth wait answer like a stop request, which is how a shutdown mid-ladder
    is driven without a thread."""

    def __init__(self, stop_after: int | None = None) -> None:
        self.now = 0.0
        self.waits: list[float] = []
        self.stop_after = stop_after

    def __call__(self) -> float:
        return self.now

    def wait(self, seconds: float) -> bool:
        self.waits.append(seconds)
        self.now += seconds
        return self.stop_after is not None and len(self.waits) >= self.stop_after


def _make_emitter(
    urls: list[str],
    send: Callable[[str, str, dict[str, str]], int],
    clock: _Clock,
    *,
    secret: str | None = None,
    **kwargs: Any,
) -> EventEmitter:
    return EventEmitter(urls, secret, send=send, monotonic=clock, wait=clock.wait, **kwargs)


def test_deliver_fans_out_with_bearer_and_json() -> None:
    calls: list[tuple[str, str, dict[str, str]]] = []

    def send(url: str, body: str, headers: dict[str, str]) -> int:
        calls.append((url, body, headers))
        return 200

    emitter = _make_emitter(["http://a/cb", "http://b/cb"], send, _Clock(), secret="shh")
    emitter.deliver(_envelope(), 0.0)

    assert [c[0] for c in calls] == ["http://a/cb", "http://b/cb"]
    assert all(c[2]["Authorization"] == "Bearer shh" for c in calls)
    assert all('"id":"evt-1"' in c[1] for c in calls)


def test_deliver_retries_then_succeeds() -> None:
    attempts = {"n": 0}

    def send(_url: str, _body: str, _headers: dict[str, str]) -> int:
        attempts["n"] += 1
        return 200 if attempts["n"] >= 3 else 503

    emitter = _make_emitter(["http://a/cb"], send, _Clock())
    emitter.deliver(_envelope(), 0.0)
    assert attempts["n"] == 3  # two failures then success, no drop


def test_deliver_retries_a_dead_sink_far_past_the_old_horizon_then_ages_out(
    caplog: pytest.LogCaptureFixture,
) -> None:
    # THE 2026-08-16 shape: the bot's Service has no endpoints for minutes. The old ladder gave up
    # ≈7.5 s in (five attempts) and dropped the `environment.error` burst; the only thing that ends
    # the ladder now is the envelope's own age.
    attempts = {"n": 0}

    def send(_url: str, _body: str, _headers: dict[str, str]) -> int:
        attempts["n"] += 1
        raise ConnectionError("refused")

    clock = _Clock()
    emitter = _make_emitter(["http://a/cb"], send, clock)
    with caplog.at_level(logging.WARNING, logger="kubecoder_controller.events"):
        emitter.deliver(_envelope(), 0.0)  # never raises

    assert attempts["n"] > 30  # not 5
    assert clock.now >= MAX_AGE_SECONDS
    dropped = [r for r in caplog.records if r.levelno == logging.ERROR]
    assert len(dropped) == 1
    assert "delivery limit" in dropped[0].getMessage()
    assert "evt-1" in dropped[0].getMessage()


def test_a_sink_that_comes_back_within_the_horizon_still_gets_the_envelope() -> None:
    # The other half of the incident: the bot returns after minutes of absence and the envelope
    # that was emitted while it was gone is delivered, not dropped.
    attempts = {"n": 0}
    clock = _Clock()

    def send(_url: str, _body: str, _headers: dict[str, str]) -> int:
        attempts["n"] += 1
        if clock.now < 600:  # ten minutes of no endpoints
            raise ConnectionError("refused")
        return 200

    emitter = _make_emitter(["http://a/cb"], send, clock)
    emitter.deliver(_envelope(), 0.0)

    assert attempts["n"] > 5
    assert clock.now >= 600


def test_the_backoff_doubles_from_the_base_and_caps_at_sixty_seconds() -> None:
    def send(_url: str, _body: str, _headers: dict[str, str]) -> int:
        return 503

    clock = _Clock()
    emitter = _make_emitter(["http://a/cb"], send, clock)
    emitter.deliver(_envelope(), 0.0)

    assert clock.waits[:9] == [0.5, 1.0, 2.0, 4.0, 8.0, 16.0, 32.0, 60.0, 60.0]
    assert set(clock.waits[7:]) == {60.0}


def test_a_successful_delivery_resets_the_ladder_to_the_base() -> None:
    # A sink that has recovered is not made to climb the outage the previous envelope did.
    outcomes = [503, 503, 503, 200, 503]

    def send(_url: str, _body: str, _headers: dict[str, str]) -> int:
        return outcomes.pop(0)

    clock = _Clock()
    emitter = _make_emitter(["http://a/cb"], send, clock)
    emitter.deliver(_envelope("evt-1"), clock.now)
    assert clock.waits == [0.5, 1.0, 2.0]  # climbed, then the 4th attempt landed

    emitter.deliver(_envelope("evt-2"), clock.now)
    assert clock.waits[3] == 0.5  # back at the base, not at 4 s


def test_a_ladder_the_sink_never_answered_is_not_reset_by_the_drop() -> None:
    # The backoff is per callback URL and lives across envelopes: only a delivery resets it, so the
    # envelope behind one that aged out keeps the cadence rather than hammering a still-dead sink.
    def send(_url: str, _body: str, _headers: dict[str, str]) -> int:
        raise ConnectionError("refused")

    clock = _Clock()
    emitter = _make_emitter(["http://a/cb"], send, clock)
    emitter.deliver(_envelope("evt-1"), 0.0)
    climbed = len(clock.waits)

    emitter.deliver(_envelope("evt-2"), clock.now)
    assert clock.waits[climbed] == 60.0


def test_deliver_drops_a_non_retryable_4xx_on_the_first_response(
    caplog: pytest.LogCaptureFixture,
) -> None:
    # The 085-rollout shape: a new bot answers a surviving old controller's payload with
    # `400 malformed event`.
    attempts = {"n": 0}

    def send(_url: str, _body: str, _headers: dict[str, str]) -> int:
        attempts["n"] += 1
        return 400

    clock = _Clock()
    emitter = _make_emitter(["http://a/cb"], send, clock)
    with caplog.at_level(logging.WARNING, logger="kubecoder_controller.events"):
        emitter.deliver(_envelope(), 0.0)

    assert attempts["n"] == 1
    assert clock.waits == []
    dropped = [r for r in caplog.records if r.levelno == logging.ERROR]
    assert len(dropped) == 1
    assert "400" in dropped[0].getMessage()
    assert "evt-1" in dropped[0].getMessage()
    assert len(caplog.records) == 1  # the drop line is the whole story, no retry warnings


def test_a_non_retryable_4xx_on_one_sink_still_delivers_to_the_others() -> None:
    seen: list[str] = []

    def send(url: str, _body: str, _headers: dict[str, str]) -> int:
        seen.append(url)
        return 400 if url == "http://a/cb" else 200

    emitter = _make_emitter(["http://a/cb", "http://b/cb"], send, _Clock())
    emitter.deliver(_envelope(), 0.0)

    assert seen == ["http://a/cb", "http://b/cb"]


@pytest.mark.parametrize("status", [408, 429, 503, 302])
def test_deliver_keeps_the_ladder_for_everything_that_is_not_a_verdict(status: int) -> None:
    attempts = {"n": 0}

    def send(_url: str, _body: str, _headers: dict[str, str]) -> int:
        attempts["n"] += 1
        return 200 if attempts["n"] >= 3 else status

    clock = _Clock()
    emitter = _make_emitter(["http://a/cb"], send, clock)
    emitter.deliver(_envelope(), 0.0)

    assert attempts["n"] == 3
    assert clock.waits == [0.5, 1.0]


def test_a_long_outage_does_not_log_a_line_per_backoff_step(
    caplog: pytest.LogCaptureFixture,
) -> None:
    attempts = {"n": 0}

    def send(_url: str, _body: str, _headers: dict[str, str]) -> int:
        attempts["n"] += 1
        raise ConnectionError("refused")

    emitter = _make_emitter(["http://a/cb"], send, _Clock())
    with caplog.at_level(logging.WARNING, logger="kubecoder_controller.events"):
        emitter.deliver(_envelope(), 0.0)

    warned = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert attempts["n"] > 30
    assert len(warned) <= MAX_AGE_SECONDS / LOG_INTERVAL_SECONDS + 1
    # Failing, and still trying: both readable from the log.
    assert "retrying until delivered" in warned[0].getMessage()
    assert "still undelivered" in warned[-1].getMessage()


def test_emit_bounds_the_queue_and_sheds_the_oldest(caplog: pytest.LogCaptureFixture) -> None:
    # emit() is called under the reconciler's global lock, so it can neither block nor fail: the
    # bound sheds at the head instead.
    emitter = _make_emitter(["http://a/cb"], lambda *_a: 200, _Clock(), max_queued=3)
    with caplog.at_level(logging.ERROR, logger="kubecoder_controller.events"):
        for n in range(6):
            emitter.emit(_envelope(f"evt-{n}"))

    assert [e.id for _at, e in emitter._pending] == ["evt-3", "evt-4", "evt-5"]
    shed = [r for r in caplog.records if "queue full" in r.getMessage()]
    assert len(shed) == 1  # three sheds, one line — the shed log is interval-throttled too


def test_a_queued_envelope_past_the_age_limit_is_dropped_without_a_send(
    caplog: pytest.LogCaptureFixture,
) -> None:
    sent: list[str] = []
    clock = _Clock()
    emitter = _make_emitter(["http://a/cb"], lambda url, *_a: (sent.append(url), 200)[1], clock)

    emitter.emit(_envelope())
    clock.now += MAX_AGE_SECONDS + 1
    with caplog.at_level(logging.ERROR, logger="kubecoder_controller.events"):
        assert emitter._drain_one() is True

    assert sent == []
    assert "delivery limit" in caplog.records[0].getMessage()


def test_a_stop_cuts_short_a_ladder_in_flight(caplog: pytest.LogCaptureFixture) -> None:
    # The lifespan teardown calls stop() on the event-loop thread; with no attempt limit an
    # in-flight ladder no longer ends on its own.
    attempts = {"n": 0}

    def send(_url: str, _body: str, _headers: dict[str, str]) -> int:
        attempts["n"] += 1
        raise ConnectionError("refused")

    clock = _Clock(stop_after=3)
    emitter = _make_emitter(["http://a/cb"], send, clock)
    with caplog.at_level(logging.WARNING, logger="kubecoder_controller.events"):
        emitter.deliver(_envelope(), 0.0)

    assert attempts["n"] == 3
    assert "undelivered" in caplog.records[-1].getMessage()


def test_stop_wakes_the_drain_thread_out_of_an_idle_wait() -> None:
    emitter = EventEmitter(["http://a/cb"], None, send=lambda *_a: 200)
    emitter.start()
    thread = emitter._thread
    assert thread is not None

    emitter.stop()  # returns promptly; no envelope ever arrived to wake the queue wait

    assert not thread.is_alive()


def test_stop_interrupts_a_real_ladder_mid_backoff() -> None:
    # The production wiring, on a real thread: no injected `wait`, so the backoff wait IS the stop
    # event's. A sink refusing every POST parks the ladder in a 30 s backoff that nothing ends by
    # itself; the lifespan teardown calls stop() on the event-loop thread and must get it back.
    first_send = threading.Event()

    def send(_url: str, _body: str, _headers: dict[str, str]) -> int:
        first_send.set()
        raise ConnectionError("refused")

    emitter = EventEmitter(["http://a/cb"], None, send=send, backoff_base=30.0)
    emitter.start()
    thread = emitter._thread
    assert thread is not None
    emitter.emit(_envelope())
    assert first_send.wait(timeout=5.0)  # the ladder has failed once and is in its backoff

    started = time.monotonic()
    emitter.stop()
    elapsed = time.monotonic() - started

    assert elapsed < 5.0  # neither the 30 s backoff nor the 10 s join timeout
    assert not thread.is_alive()  # and not left POSTing into the teardown


def test_disabled_emitter_is_noop() -> None:
    emitter = EventEmitter([], None)
    assert emitter.enabled is False
    emitter.emit(_envelope())  # no URLs → silently dropped, no thread needed


def test_deliver_keeps_unset_optional_as_null_key(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # A stopped env (op=stop, no pod) has pod=None — under the old exclude_none the "pod" key
    # would have been dropped; it must now be present-but-null, matching the REST surface.

    cache = LiveCache()
    store = make_store(config, settings, metadata_store, cache, WorkerStatusCache())
    write_env(metadata_store, "e-null", "pvginkel/DA", op=EnvOp.stop)
    env = store.get("e-null")
    assert env is not None and env.pod is None

    envelope = EventEnvelope(
        id="evt-null",
        type=EventType.stopped,
        time=datetime.now(UTC),
        env_id="e-null",
        data=env,
    )

    bodies: list[str] = []

    def send(_url: str, body: str, _headers: dict[str, str]) -> int:
        bodies.append(body)
        return 200

    emitter = _make_emitter(["http://a/cb"], send, _Clock())
    emitter.deliver(envelope, 0.0)

    assert '"pod":null' in bodies[0]


# --- the poison-record repair's own emit (slice 063) ------------------------------------


def test_the_startup_baseline_emits_error_for_a_record_it_repaired(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # THE case this exception exists for, driven through the startup path: `baseline` is emit-free
    # by design and seeds `_last` for every env it walks, so a corruption met there would be
    # repaired, seeded as `error`, and then never emit — the transition and detail gates are both
    # false forever after. A test written against a mid-life reconcile passes without the exception
    # existing at all, which is why this one goes through watch.start() → on_synced → baseline.
    emitter = CaptureEmitter()
    ctx = make_context(config, settings, metadata_store, emitter=emitter)
    write_env(metadata_store, "e-ok", "pvginkel/DA", manifest=SAMPLE_MANIFEST)
    write_corrupt_env(metadata_store, "e-poison")

    # Pre-arm the stop flag, then start(). The synchronous half runs in full (resync → on_synced);
    # the three threads start() still spawns read the set flag on their first check and exit
    # without opening a stream, so no replayed reconcile can race the assertions.
    ctx.watch.stop()
    ctx.watch.start()

    assert [(e.type, e.env_id) for e in emitter.events] == [(EventType.error, "e-poison")]
    assert emitter.events[0].data.status == EnvStatus.error
    assert QUARANTINE_FILENAME in (emitter.events[0].data.issues[0].detail or "")


def test_the_repair_emits_once_per_corruption_not_once_per_read(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # The repair happens once — the record is valid afterwards — so no number of READERS multiplies
    # the announcement, however many of them the projection and the dead-weight index build take.
    emitter = CaptureEmitter()
    ctx = make_context(config, settings, metadata_store, emitter=emitter)
    write_corrupt_env(metadata_store, "e-poison")

    assert ctx.store.get("e-poison") is not None
    ctx.store.list()

    assert [e.type for e in emitter.events] == [EventType.error]


def test_a_mid_life_corruption_announces_the_repair_and_the_transition_it_caused(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # The other half of the picture, and the one the reconciler is still in charge of: a record that
    # goes poison while the process is up is met by a reconcile, and TWO envelopes leave — the
    # repair's own (the exception that carries the startup path, where nothing else would) and the
    # ordinary transition into `error` the reconciler then genuinely observes. Both are
    # `environment.error` carrying the same Environment, so they land on one card (the bot edits a
    # tracked message rather than re-notifying). The guarantee is that the fault is never silent —
    # not that exactly one envelope leaves the controller — and the record is valid afterwards, so
    # the reconcile after that is quiet again.
    reconciler, _cache, _wsc, emitter = _reconciler(config, settings, metadata_store)
    metadata_store.on_quarantine = reconciler.emit_error  # the wiring both roots make
    write_env(metadata_store, "e-1", "pvginkel/A", manifest=SAMPLE_MANIFEST)
    reconciler.reconcile("e-1")  # seeds _last with the healthy status
    seeded = len(emitter.events)

    write_corrupt_env(metadata_store, "e-1")
    reconciler.reconcile("e-1")
    quiet_from = len(emitter.events)
    reconciler.reconcile("e-1")

    assert [e.type for e in emitter.events[seeded:quiet_from]] == [
        EventType.error,
        EventType.error,
    ]
    assert emitter.events[quiet_from:] == []


# --- reconcile is ONE atomic unit, and the lock edge it opens is one-way (slice 063) ----


class ParkingStore:
    """An ``EnvironmentStore``-shaped stub whose FIRST ``get`` parks the calling thread inside the
    derive and then hands back the STALE snapshot; every later ``get`` returns the fresh one.

    Two REAL threads, deliberately: the reconciler's ``_lock`` is a plain non-reentrant
    ``threading.Lock``, so a same-thread re-entrant hook (a nested reconcile fired from inside
    ``get``) would deadlock rather than reproduce the interleaving under test."""

    def __init__(self, stale: Environment, fresh: Environment) -> None:
        self._stale = stale
        self._fresh = fresh
        self._calls = 0
        self._calls_lock = threading.Lock()
        self.parked = threading.Event()
        self.release = threading.Event()

    def get(self, _env_id: str) -> Environment:
        with self._calls_lock:
            self._calls += 1
            first = self._calls == 1
        if not first:
            return self._fresh
        self.parked.set()
        assert self.release.wait(5), "the parked derive was never released"
        return self._stale

    def live_pod(self, _env_id: str) -> LivePod | None:
        # The restart trigger is not what is under test, and a ``None`` fingerprint fires nothing —
        # so both snapshots answer the same, whichever thread asks.
        return None


def test_a_stale_snapshot_can_never_emit_after_a_newer_one(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # R4: derive, compare and enqueue are ONE unit. Two threads reconcile the same env — the first
    # parked inside its derive holding the `provisioning` snapshot, the second running a complete
    # reconcile off the `running` one. With the derive outside the lock the parked thread wakes and
    # enqueues `provisioning` AFTER `ready`, and writes that stale status back into `_last` — so the
    # card is left wrong and the controller then stays quiet about it.
    write_env(metadata_store, "e-1", "pvginkel/DA", op=EnvOp.create)
    cache = LiveCache()
    real = make_store(config, settings, metadata_store, cache, WorkerStatusCache())
    provisioning = real.get("e-1")
    cache.set_pod("e-1", _ready_pod())
    running = real.get("e-1")
    assert (provisioning.status, running.status) == (EnvStatus.provisioning, EnvStatus.running)

    emitter = CaptureEmitter()
    store = ParkingStore(provisioning, running)
    rec = EventReconciler(
        store,  # type: ignore[arg-type]
        metadata_store,
        emitter,
        EnvStateHub(store.get),
        FleetStreamHub(_cursors(metadata_store)),
    )
    fresh_done = threading.Event()

    def _fresh_reconcile() -> None:
        rec.reconcile("e-1")
        fresh_done.set()

    stale = threading.Thread(target=rec.reconcile, args=("e-1",), name="stale-reconcile")
    fresh = threading.Thread(target=_fresh_reconcile, name="fresh-reconcile")
    stale.start()
    assert store.parked.wait(5), "the first reconcile never reached its derive"
    fresh.start()
    try:
        # The atomicity itself: the newer reconcile cannot get past the older one's derive.
        # Asserting it here — not only on the emitted order — is what makes the test fail on the
        # interleaving rather than on a lucky schedule.
        assert not fresh_done.wait(0.3), (
            "the second reconcile ran while the first was still deriving"
        )
    finally:
        store.release.set()  # a failed assertion must unpark the thread, never hang it
    for thread in (stale, fresh):
        thread.join(timeout=10)
        assert not thread.is_alive(), f"{thread.name} did not finish — the reconciler deadlocked"

    assert [e.type for e in emitter.events] == [EventType.provisioning, EventType.ready]
    assert rec._last["e-1"] is EnvStatus.running  # …and the newer state is the one recorded


class LockTrackingStore(MetadataStore):
    """A store that remembers, per thread, which env locks that thread is currently holding — the
    only seam from which "this reconcile was entered under a store lock" is observable at all."""

    def __init__(self, root: Path) -> None:
        super().__init__(root)
        self._holds = threading.local()

    def held_here(self) -> list[str]:
        ids: list[str] | None = getattr(self._holds, "ids", None)
        if ids is None:
            ids = []
            self._holds.ids = ids
        return ids

    @contextmanager
    def locked(self, env_id: str) -> Iterator[None]:
        held = self.held_here()
        held.append(env_id)
        try:
            with super().locked(env_id):
                yield
        finally:
            held.pop()


class UndeletablePodCore(FakeCoreV1):
    """A cluster whose pod delete always fails — graceful and force alike — so the boot roll runs
    into its failure recorder, the third holder of the store's per-env lock."""

    def delete_namespaced_pod(self, name: str, _ns: str, **_kwargs: Any) -> Any:
        raise _api_exception(500)


def test_no_holder_of_a_metadata_env_lock_reconciles_while_holding_it(
    config: ControllerConfig, settings: Settings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The acyclicity invariant the atomic reconcile rests on. The reconciler lock now sits above the
    # per-env metadata lock (the derive is inside it, and the poison-record repair takes that lock),
    # so the edge is safe only while it runs ONE WAY: nothing may enter `reconcile` already holding
    # an env lock. Driven over all THREE holders outside the store — the pod-alive stamp and the
    # departure record through the composed change hook that wires them ahead of the reconciler, and
    # the upgrade roll's failure recorder — each asserted to have really run, so the test cannot
    # pass by never reaching the lock at all.
    meta = LockTrackingStore(tmp_path / "zfs")
    entries: list[list[str]] = []
    reconcile = EventReconciler.reconcile

    def watched(self: EventReconciler, env_id: str) -> None:
        entries.append(list(meta.held_here()))
        reconcile(self, env_id)

    monkeypatch.setattr(EventReconciler, "reconcile", watched)

    core = FakeCoreV1()
    context = make_context(config, settings, meta, core_v1=core)
    on_change = context.watch._on_change
    write_env(meta, "e-live", "pvginkel/DA", op=EnvOp.create)
    seed_pod(core, "e-live")
    context.cache.set_pod("e-live", _ready_pod())
    on_change("e-live")
    assert meta.read("e-live").pod_alive_at is not None  # holder 1 (pod_alive.observe) ran

    terminating = seed_pod(core, "e-live", deleting=True, ready=False)
    context.cache.set_pod("e-live", live_pod_from_obj(terminating))
    on_change("e-live")
    assert meta.read("e-live").has_error  # holder 2 (departure.check) ran

    # Holder 3 gets its own context because it needs a cluster that refuses every pod delete; the
    # share is shared, and the already-errored `e-live` is not a roll candidate.
    roll_core = UndeletablePodCore()
    roll_context = make_context(config, settings, meta, core_v1=roll_core)
    write_env(meta, "e-wedged", "pvginkel/DA", op=EnvOp.start)
    stale_pod = seed_pod(roll_core, "e-wedged", deployment_id="2026-07-01 08:00:00Z")
    roll_context.cache.set_pod("e-wedged", live_pod_from_obj(stale_pod))
    roll_context.upgrade_roll.roll()
    assert meta.read("e-wedged").has_error  # holder 3 (upgrade_roll's recorder) ran

    assert len(entries) >= 3
    assert [held for held in entries if held] == []
