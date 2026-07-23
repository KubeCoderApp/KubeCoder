from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from kubecoder_contracts import (
    EnvironmentDeletedData,
    EnvStatus,
    EventEnvelope,
    EventType,
)
from kubecoder_controller.config import ControllerConfig, Settings
from kubecoder_controller.events import EventEmitter, EventReconciler
from kubecoder_controller.live import LiveCache, LivePod, WorkerStatusCache
from kubecoder_controller.metadata import EnvOp, MetadataStore

from .conftest import SAMPLE_DEPLOYMENT_ID, make_store, seed_worker_status, write_env

# --- EventReconciler (status-transition → event) ---------------------------------------


class CaptureEmitter:
    def __init__(self) -> None:
        self.events: list[EventEnvelope] = []

    def emit(self, envelope: EventEnvelope) -> None:
        self.events.append(envelope)


def _reconciler(config: ControllerConfig, settings: Settings, meta: MetadataStore):

    cache = LiveCache()
    worker_status_cache = WorkerStatusCache()
    store = make_store(config, settings, meta, cache, worker_status_cache)
    emitter = CaptureEmitter()
    return EventReconciler(store, meta, emitter), cache, worker_status_cache, emitter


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
    from kubecoder_contracts import EnvIssue, IssueSeverity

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
    # the restart reason rides the event payload on the issue channel (slice 103 retired the
    # `pod.restart` advisory it used to ride on); the pod block keeps the plain count
    assert env.pod is not None and env.pod.restart_count == 1
    assert [i.detail for i in env.issues] == ["OOMKilled (exit 137)"]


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
        _restarted_pod(
            restart_count=3, reason="CrashLoopBackOff", exit_code=None, ready=False
        ),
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
    cache.set_pod(
        "r-10", _restarted_pod(restart_count=1, ready=False, phase="Running")
    )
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


# --- setup-change trigger (slice 031, #75/D097, CT-01/CT-02) ---------------------------


def _write_setup(
    wsc: WorkerStatusCache, env_id: str, setup: dict[str, Any] | None
) -> None:
    """Seed the in-memory worker-status cache entry with a given setup blob (or none), so a
    subsequent reconcile re-reads the advanced setup line during projection (slice 044 — the
    setup line is now presence-derived from the cache, not the old on-disk worker-status.json)."""
    seed_worker_status(wsc, env_id, session_state="running", setup=setup)


def _setup(overall: str, *steps: tuple[str, str]) -> dict[str, Any]:
    return {
        "overall": overall,
        "steps": [
            {"name": name, "command": f"run {name}", "status": status}
            for name, status in steps
        ],
    }


def test_setup_advance_on_running_env_emits_ready(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # TS-02-01: a running env whose setup advances (status unchanged) emits exactly one extra
    # env-update typed ready (first build via _event_for), carrying the advanced setup.
    rec, cache, wsc, emitter = _reconciler(config, settings, metadata_store)
    write_env(metadata_store, "s-1", "pvginkel/DA", op=EnvOp.create)
    _write_setup(wsc, "s-1", _setup("running", ("a", "running")))
    cache.set_pod("s-1", _ready_pod())

    rec.reconcile("s-1")  # ready pod → status running → first-sight emits ready
    assert [e.type for e in emitter.events] == [EventType.ready]
    baseline = len(emitter.events)

    _write_setup(wsc, "s-1", _setup("running", ("a", "succeeded"), ("b", "running")))
    rec.reconcile("s-1")  # status still running, setup advanced → one more ready
    new = emitter.events[baseline:]
    assert [e.type for e in new] == [EventType.ready]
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
    assert new[0].data.setup is not None
    assert new[0].data.setup.overall.value == "succeeded"


def test_setup_advance_on_resumed_env_emits_started(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # TS-02-03: a start-op (resume) env preserves the _event_for resume word — the setup-driven
    # emit is typed started, not ready.
    rec, cache, wsc, emitter = _reconciler(config, settings, metadata_store)
    write_env(metadata_store, "s-3", "pvginkel/DA", op=EnvOp.start)
    _write_setup(wsc, "s-3", _setup("running", ("a", "running")))
    cache.set_pod("s-3", _ready_pod())
    rec.reconcile("s-3")  # starting (no pod)? pod set → started
    baseline = len(emitter.events)

    _write_setup(wsc, "s-3", _setup("succeeded", ("a", "succeeded")))
    rec.reconcile("s-3")
    new = emitter.events[baseline:]
    assert [e.type for e in new] == [EventType.started]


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


def test_env_none_drops_tracked_setup(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # The tracked setup entry is dropped when the env disappears, alongside _last/_last_restart.
    rec, cache, wsc, _emitter = _reconciler(config, settings, metadata_store)
    write_env(metadata_store, "s-7", "pvginkel/DA", op=EnvOp.create)
    _write_setup(wsc, "s-7", _setup("running", ("a", "running")))
    cache.set_pod("s-7", _ready_pod())
    rec.reconcile("s-7")
    assert "s-7" in rec._last_setup

    metadata_store.metadata_path("s-7").unlink()  # the env disappears → store.get is None
    rec.reconcile("s-7")  # env is None now
    assert "s-7" not in rec._last_setup
    assert "s-7" not in rec._last
    assert "s-7" not in rec._last_restart


# --- status_reason-change trigger (slice 044, #13, CT-09) ------------------------------


def _pulling_pod(image: str | None = "registry:5000/foo:latest") -> LivePod:
    """A not-ready, pull-waiting pod → derived provisioning, curated status_reason
    'Downloading <image>' / 'Image pull failed: <image>' / 'Starting pod'."""
    return LivePod(
        phase="Pending", ready=False, waiting_reason="Pulling", waiting_image=image
    )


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
    # status_reason); _last_status_reason is advanced so the next reconcile is quiet.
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


def test_status_reason_deduped_within_pass_against_setup(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # TS-05-03 (setup half): a pass where the SETUP changes AND the status_reason changes WITHOUT
    # a status change fires exactly ONE event (the setup envelope already carries the fresh
    # status_reason); the status_reason event is suppressed and its baseline is advanced so the
    # next reconcile is quiet. A still-provisioning, pull-waiting env keeps status == provisioning
    # across both changes, so the only collapse is setup-vs-status_reason (no transition).
    rec, cache, wsc, emitter = _reconciler(config, settings, metadata_store)
    write_env(metadata_store, "sr-4", "pvginkel/DA", op=EnvOp.create)
    _write_setup(wsc, "sr-4", _setup("running", ("a", "running")))
    cache.set_pod("sr-4", _pulling_pod("registry:5000/foo:latest"))
    rec.reconcile("sr-4")  # provisioning, reason "Downloading foo", setup S1 → one event seeds all
    baseline = len(emitter.events)

    # Advance BOTH the pull image (→ status_reason) AND the setup in one pass; status stays
    # provisioning (the pod is still not ready), so there is no transition — only the setup +
    # status_reason both change, and they collapse to one emit.
    _write_setup(wsc, "sr-4", _setup("running", ("a", "succeeded"), ("b", "running")))
    cache.set_pod("sr-4", _pulling_pod("registry:5000/bar:2.0"))
    rec.reconcile("sr-4")
    new = emitter.events[baseline:]
    assert len(new) == 1  # exactly one event — the status_reason event was deduped against setup
    assert new[0].data.status == EnvStatus.provisioning
    assert new[0].data.status_reason == "Downloading registry:5000/bar:2.0"
    assert new[0].data.setup is not None
    assert [s.name for s in new[0].data.setup.steps] == ["a", "b"]

    rec.reconcile("sr-4")  # both baselines advanced → quiet
    assert emitter.events[baseline:] == new


def test_status_reason_seeded_silently_on_baseline_and_first_sight(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # TS-05-04: baseline() and first-sight reconcile seed _last_status_reason WITHOUT emitting a
    # spurious re-announce of an already-present reason.
    rec, cache, _wsc, emitter = _reconciler(config, settings, metadata_store)
    write_env(metadata_store, "sr-5", "pvginkel/DA", op=EnvOp.create)
    cache.set_pod("sr-5", _pulling_pod())

    rec.baseline()  # provisioning + reason "Downloading ..." → seeded, no emit
    assert "sr-5" in rec._last_status_reason
    assert rec._last_status_reason["sr-5"] == "Downloading registry:5000/foo:latest"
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
    assert rec._last_status_reason["sr-6"] == "Downloading registry:5000/foo:latest"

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


def test_status_reason_dict_cleared_on_delete_and_env_none(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # TS-05-05: _last_status_reason pops the env's entry on emit_deleted AND on the env-None
    # cleanup path, alongside _last/_last_restart/_last_setup.
    rec, cache, _wsc, _emitter = _reconciler(config, settings, metadata_store)
    write_env(metadata_store, "sr-7", "pvginkel/DA", op=EnvOp.create)
    cache.set_pod("sr-7", _pulling_pod())
    rec.reconcile("sr-7")
    assert "sr-7" in rec._last_status_reason

    rec.emit_deleted("sr-7", "pvginkel/DA", None)
    assert "sr-7" not in rec._last_status_reason

    # env-None cleanup path drops it too.
    write_env(metadata_store, "sr-8", "pvginkel/DA", op=EnvOp.create)
    cache.set_pod("sr-8", _pulling_pod())
    rec.reconcile("sr-8")
    assert "sr-8" in rec._last_status_reason
    metadata_store.metadata_path("sr-8").unlink()  # store.get → None
    rec.reconcile("sr-8")
    assert "sr-8" not in rec._last_status_reason
    assert "sr-8" not in rec._last
    assert "sr-8" not in rec._last_restart
    assert "sr-8" not in rec._last_setup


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

    emitter = EventEmitter(["http://a/cb"], None, send=send, sleep=lambda _s: None)
    emitter.deliver(envelope)

    assert '"pod":null' in bodies[0]
