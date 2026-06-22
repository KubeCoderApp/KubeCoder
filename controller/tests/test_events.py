from __future__ import annotations

import json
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
    )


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

    rec.reconcile("e-2")  # starting → starting event
    cache.set_pod("e-2", _ready_pod())
    rec.reconcile("e-2")  # started

    assert [e.type for e in emitter.events] == [EventType.starting, EventType.started]
    assert emitter.events[0].data.status == EnvStatus.starting


def test_stop_emits_stopped_when_pod_goes(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    rec, cache, emitter = _reconciler(config, settings, metadata_store)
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
    rec, cache, emitter = _reconciler(config, settings, metadata_store)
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


# --- environment.restarted trigger (slice 007, CT-09/CT-10, V19, NEW-1) ----------------


def test_clean_running_env_emits_no_restarted(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    rec, cache, emitter = _reconciler(config, settings, metadata_store)
    write_env(metadata_store, "r-1", "pvginkel/DA", op=EnvOp.create)
    cache.set_pod("r-1", _ready_pod())

    rec.reconcile("r-1")  # ready (first sight: seeds clean fingerprint)
    rec.reconcile("r-1")  # unchanged

    assert EventType.restarted not in [e.type for e in emitter.events]


def test_new_involuntary_restart_emits_one_restarted(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    rec, cache, emitter = _reconciler(config, settings, metadata_store)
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
    assert env.pod is not None and env.pod.restart is not None
    assert env.pod.restart.reason == "OOMKilled"
    assert env.pod.restart.exit_code == 137


def test_repeat_reconcile_of_same_restart_does_not_reemit(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    rec, cache, emitter = _reconciler(config, settings, metadata_store)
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
    rec, cache, emitter = _reconciler(config, settings, metadata_store)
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
    rec, cache, emitter = _reconciler(config, settings, metadata_store)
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
    rec, cache, emitter = _reconciler(config, settings, metadata_store)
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
    rec, cache, emitter = _reconciler(config, settings, metadata_store)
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
    rec, cache, emitter = _reconciler(config, settings, metadata_store)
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
    rec, cache, emitter = _reconciler(config, settings, metadata_store)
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
    rec, cache, emitter = _reconciler(config, settings, metadata_store)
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
    rec, cache, emitter = _reconciler(config, settings, metadata_store)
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


def test_emit_agent_notification_does_not_perturb_last(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    rec, cache, _emitter = _reconciler(config, settings, metadata_store)
    write_env(metadata_store, "e-9", "pvginkel/DA", op=EnvOp.create)
    cache.set_pod("e-9", _ready_pod())
    rec.baseline()

    before = dict(rec._last)
    rec.emit_agent_notification("e-9", "ping")
    assert rec._last == before  # a notification is not a status transition


# --- setup-change trigger (slice 031, #75/D097, CT-01/CT-02) ---------------------------


def _write_setup(meta: MetadataStore, env_id: str, setup: dict[str, Any] | None) -> None:
    """Rewrite the on-disk worker-status.json with a given setup blob (or none), so a
    subsequent reconcile re-reads the advanced setup line during projection."""
    ws_path = meta.env_dir(env_id) / "work" / ".kubecoder" / "worker-status.json"
    ws_path.parent.mkdir(parents=True, exist_ok=True)
    body: dict[str, Any] = {"sessionState": "running"}
    if setup is not None:
        body["setup"] = setup
    ws_path.write_text(json.dumps(body), encoding="utf-8")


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
    rec, cache, emitter = _reconciler(config, settings, metadata_store)
    write_env(metadata_store, "s-1", "pvginkel/DA", op=EnvOp.create)
    _write_setup(metadata_store, "s-1", _setup("running", ("a", "running")))
    cache.set_pod("s-1", _ready_pod())

    rec.reconcile("s-1")  # ready pod → status running → first-sight emits ready
    assert [e.type for e in emitter.events] == [EventType.ready]
    baseline = len(emitter.events)

    _write_setup(metadata_store, "s-1", _setup("running", ("a", "succeeded"), ("b", "running")))
    rec.reconcile("s-1")  # status still running, setup advanced → one more ready
    new = emitter.events[baseline:]
    assert [e.type for e in new] == [EventType.ready]
    assert new[0].data.setup is not None
    assert [s.name for s in new[0].data.setup.steps] == ["a", "b"]


def test_setup_reaching_terminal_emits_again(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # TS-02-02: the setup reaches a terminal overall=succeeded → one more env-update carrying it.
    rec, cache, emitter = _reconciler(config, settings, metadata_store)
    write_env(metadata_store, "s-2", "pvginkel/DA", op=EnvOp.create)
    _write_setup(metadata_store, "s-2", _setup("running", ("a", "running")))
    cache.set_pod("s-2", _ready_pod())
    rec.reconcile("s-2")
    baseline = len(emitter.events)

    _write_setup(metadata_store, "s-2", _setup("succeeded", ("a", "succeeded")))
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
    rec, cache, emitter = _reconciler(config, settings, metadata_store)
    write_env(metadata_store, "s-3", "pvginkel/DA", op=EnvOp.start)
    _write_setup(metadata_store, "s-3", _setup("running", ("a", "running")))
    cache.set_pod("s-3", _ready_pod())
    rec.reconcile("s-3")  # starting (no pod)? pod set → started
    baseline = len(emitter.events)

    _write_setup(metadata_store, "s-3", _setup("succeeded", ("a", "succeeded")))
    rec.reconcile("s-3")
    new = emitter.events[baseline:]
    assert [e.type for e in new] == [EventType.started]


def test_unchanged_setup_does_not_re_emit(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # TS-02-04: a poke + a resync replay with no setup transition emit nothing (change-gated).
    rec, cache, emitter = _reconciler(config, settings, metadata_store)
    write_env(metadata_store, "s-4", "pvginkel/DA", op=EnvOp.create)
    _write_setup(metadata_store, "s-4", _setup("succeeded", ("a", "succeeded")))
    cache.set_pod("s-4", _ready_pod())
    rec.reconcile("s-4")  # ready, with setup
    baseline = len(emitter.events)

    rec.reconcile("s-4")  # env-changed poke, identical setup → no emit
    rec.reconcile("s-4")  # watch resync, identical setup → no emit
    assert emitter.events[baseline:] == []


def test_baseline_seeds_setup_without_emitting(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # TS-02-05: baseline() seeds the tracked setup without emitting; a steady-state running env
    # with an unchanged terminal setup is never spuriously re-rendered.
    rec, cache, emitter = _reconciler(config, settings, metadata_store)
    write_env(metadata_store, "s-5", "pvginkel/DA", op=EnvOp.create)
    _write_setup(metadata_store, "s-5", _setup("succeeded", ("a", "succeeded")))
    cache.set_pod("s-5", _ready_pod())

    rec.baseline()  # records status + setup, no emit
    rec.reconcile("s-5")  # same status, same setup → silent
    assert emitter.events == []


def test_status_transition_setup_flip_emits_one_event_and_stays_quiet(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # TS-02-06: on a reconcile where the status changes (running→stopping) AND the projected
    # setup flips to None (Concern B suppression), exactly ONE event fires (the status event,
    # carrying setup=None); the within-pass dedup advances the baseline so the next stopping
    # reconcile is silent.
    rec, cache, emitter = _reconciler(config, settings, metadata_store)
    write_env(metadata_store, "s-6", "pvginkel/DA", op=EnvOp.create)
    _write_setup(metadata_store, "s-6", _setup("succeeded", ("a", "succeeded")))
    cache.set_pod("s-6", _ready_pod())
    rec.baseline()  # running, setup S1 → seeded, no emit

    metadata_store.set_op("s-6", EnvOp.stop)  # → stopping (pod still present)
    rec.reconcile("s-6")
    transition = emitter.events
    assert [e.type for e in transition] == [EventType.stopping]
    assert transition[0].data.setup is None  # Concern B: setup suppressed on stopping

    # The next stopping reconcile (setup still None, status still stopping) is silent.
    rec.reconcile("s-6")
    assert [e.type for e in emitter.events] == [EventType.stopping]


def test_env_none_drops_tracked_setup(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # The tracked setup entry is dropped when the env disappears, alongside _last/_last_restart.
    rec, cache, _emitter = _reconciler(config, settings, metadata_store)
    write_env(metadata_store, "s-7", "pvginkel/DA", op=EnvOp.create)
    _write_setup(metadata_store, "s-7", _setup("running", ("a", "running")))
    cache.set_pod("s-7", _ready_pod())
    rec.reconcile("s-7")
    assert "s-7" in rec._last_setup

    metadata_store.metadata_path("s-7").unlink()  # the env disappears → store.get is None
    rec.reconcile("s-7")  # env is None now
    assert "s-7" not in rec._last_setup
    assert "s-7" not in rec._last
    assert "s-7" not in rec._last_restart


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
    from kubecoder_controller.store import EnvironmentStore

    cache = LiveCache()
    store = EnvironmentStore(config, settings, metadata_store, cache)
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
