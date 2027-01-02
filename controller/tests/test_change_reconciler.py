from __future__ import annotations

import asyncio
import logging
import shutil
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from kubecoder_contracts import Environment, EnvStatus, SessionMode, SessionView, TunnelState
from kubecoder_controller.change_reconciler import ChangeReconciler
from kubecoder_controller.config import ControllerConfig, Settings
from kubecoder_controller.env_state_stream import EnvStateHub
from kubecoder_controller.live import LiveCache, LivePod, WorkerStatusCache, live_pod_from_obj
from kubecoder_controller.metadata import QUARANTINE_FILENAME, EnvOp, MetadataStore
from kubecoder_controller.store import EnvironmentStore, Projection

from .conftest import (
    SAMPLE_CONFIG,
    SAMPLE_DEPLOYMENT_ID,
    SAMPLE_MANIFEST,
    FakeCoreV1,
    RecordingFleetHub,
    _api_exception,
    make_context,
    make_store,
    seed_pod,
    seed_worker_status,
    session_entry,
    session_view,
    write_corrupt_env,
    write_env,
    write_session_registry,
)

# --- the chokepoint's feed into the two state streams ------------------------------------


class RecordingHub(EnvStateHub):
    """The real per-env hub, plus the call log — the feed is what these tests assert on. It records
    every projection it is HANDED, including the ones its own gate then suppresses."""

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


def _reconciler(
    config: ControllerConfig, settings: Settings, meta: MetadataStore
) -> tuple[ChangeReconciler, LiveCache, WorkerStatusCache, RecordingHub, RecordingFleetHub]:
    cache = LiveCache()
    worker_status_cache = WorkerStatusCache()
    store = make_store(config, settings, meta, cache, worker_status_cache)
    hub = RecordingHub(store)
    fleet = RecordingFleetHub(meta.root)
    return ChangeReconciler(store, hub, fleet), cache, worker_status_cache, hub, fleet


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


def _restarted_pod(restart_count: int) -> LivePod:
    return LivePod(
        phase="Running",
        ready=True,
        node_name="srvk8s4",
        pod_ip="10.0.0.1",
        restart_count=restart_count,
        restart_reason="OOMKilled",
        restart_exit_code=137,
        deployment_id=SAMPLE_DEPLOYMENT_ID,
    )


def _setup(overall: str, *steps: tuple[str, str]) -> dict[str, Any]:
    return {
        "overall": overall,
        "steps": [
            {"name": name, "command": f"run {name}", "status": status} for name, status in steps
        ],
    }


def test_every_projection_the_reconciler_derives_reaches_the_state_hub(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # The stream is fed from the ONE change-detection point, and unconditionally: the hub sees the
    # projection on every reconcile, including the passes its own gate keeps quiet, so it never
    # needs a second observation of the cluster to decide what to push.
    rec, cache, _wsc, hub, _fleet = _reconciler(config, settings, metadata_store)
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
    # A window attached before the watch's first sync gets its per-env snapshot from this pass.
    rec, cache, _wsc, hub, _fleet = _reconciler(config, settings, metadata_store)
    write_env(metadata_store, "b-1", "pvginkel/DA", op=EnvOp.create)
    write_env(metadata_store, "b-2", "pvginkel/DA", op=EnvOp.create)
    cache.set_pod("b-1", _ready_pod())

    rec.baseline()

    assert sorted(e for e, _s, _n in hub.published) == ["b-1", "b-2"]


def test_an_env_that_is_gone_is_forgotten_by_the_hub(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # Both routes out: a reconcile that can no longer project the env, and the delete path's own.
    rec, _cache, _wsc, hub, _fleet = _reconciler(config, settings, metadata_store)

    rec.reconcile("gone-1")
    rec.forget("gone-2")

    assert hub.forgotten == ["gone-1", "gone-2"]
    assert hub.published == []


def test_every_projection_reaches_the_fleet_stream_as_well(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # One chokepoint, two streams: the fleet hub is handed every projection this reconciler
    # derives, for every env, so the fleet-wide stream needs no observation of its own either.
    rec, cache, _wsc, _hub, fleet = _reconciler(config, settings, metadata_store)
    write_env(metadata_store, "f-1", "pvginkel/DA", op=EnvOp.create)
    write_env(metadata_store, "f-2", "pvginkel/DA", op=EnvOp.create)

    rec.reconcile("f-1")
    cache.set_pod("f-1", _ready_pod())
    rec.reconcile("f-1")
    rec.reconcile("f-1")  # nothing moved — handed over all the same
    rec.reconcile("f-2")

    assert [(e.env_id, e.status) for e in fleet.handed] == [
        ("f-1", EnvStatus.provisioning),
        ("f-1", EnvStatus.running),
        ("f-1", EnvStatus.running),
        ("f-2", EnvStatus.provisioning),
    ]


def test_a_status_transition_rides_one_frame_carrying_the_whole_environment(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # What a client is told about a lifecycle moment: the whole projection, once, and no word about
    # what to call it. The bot derives `Creating…`/`Ready` from the status it watches the env
    # arrive at — the controller ships the arrival and nothing else.
    rec, cache, _wsc, _hub, fleet = _reconciler(config, settings, metadata_store)
    write_env(metadata_store, "e-1", "pvginkel/DA", op=EnvOp.create)

    rec.reconcile("e-1")  # provisioning (no pod)
    cache.set_pod("e-1", _ready_pod())
    rec.reconcile("e-1")  # running

    assert [e.status for e in fleet.published] == [EnvStatus.provisioning, EnvStatus.running]
    assert all(e.env_id == "e-1" for e in fleet.published)
    assert fleet.published[-1].pod is not None  # the whole Environment, not a delta


def test_an_address_that_comes_or_changes_rides_a_frame_with_every_link_on_it(
    settings: Settings, metadata_store: MetadataStore
) -> None:
    # Through the composed hook, from the event the watch delivers to the frame: an env without a
    # DNS name gets its links, and loses the warning about them, with nothing restarted.
    config = ControllerConfig.model_validate({**SAMPLE_CONFIG, "exposure": {}})
    fleet = RecordingFleetHub(metadata_store.root)
    core = FakeCoreV1()
    context = make_context(config, settings, metadata_store, core_v1=core, fleet_hub=fleet)
    write_env(metadata_store, "e-1", "acme/widgets", op=EnvOp.create, manifest=SAMPLE_MANIFEST)
    pod = seed_pod(core, "e-1", deployment_id=SAMPLE_DEPLOYMENT_ID)
    service = {"metadata": pod["metadata"]}
    context.watch.on_event("services", {"type": "ADDED", "object": service})
    context.watch.on_event("pods", {"type": "ADDED", "object": pod})

    def last_frame() -> tuple[str | None, str | None, int]:
        env = fleet.published[-1]
        assert env.status is EnvStatus.running
        return env.endpoints.host, env.ports[0].url, len(env.issues)

    assert last_frame() == (None, None, 1)
    for address in ("192.0.2.37", "192.0.2.38"):
        service = {**service, "status": {"load_balancer": {"ingress": [{"ip": address}]}}}
        context.watch.on_event("services", {"type": "MODIFIED", "object": service})
        assert last_frame() == (address, f"http://{address}:5000", 0)


def test_an_unchanged_projection_is_handed_over_and_rides_no_frame(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # The gate is the hub's, not the reconciler's: a repeat reconcile of an env that has not moved
    # reaches the hub and stops there, so a client that stops draining is never woken for nothing.
    rec, _cache, _wsc, _hub, fleet = _reconciler(config, settings, metadata_store)
    write_env(metadata_store, "e-6", "pvginkel/DA", op=EnvOp.create)

    rec.reconcile("e-6")
    rec.reconcile("e-6")  # unchanged provisioning

    assert len(fleet.handed) == 2
    assert [e.status for e in fleet.published] == [EnvStatus.provisioning]


def test_a_detail_change_under_an_unchanged_status_rides_a_frame(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # The gate compares the whole ``Environment``, so a running env whose setup line advances — its
    # status untouched — still reaches its subscribers. That is what re-renders the standing card
    # while a steady-state running env stays silent.
    rec, cache, wsc, _hub, fleet = _reconciler(config, settings, metadata_store)
    write_env(metadata_store, "s-1", "pvginkel/DA", op=EnvOp.create)
    seed_worker_status(wsc, "s-1", setup=_setup("running", ("a", "running")))
    cache.set_pod("s-1", _ready_pod())
    rec.reconcile("s-1")
    fleet.published.clear()

    seed_worker_status(
        wsc,
        "s-1",
        setup=_setup("running", ("a", "succeeded"), ("b", "running")),
    )
    rec.reconcile("s-1")

    assert [e.status for e in fleet.published] == [EnvStatus.running]  # no arrival, still a frame
    setup = fleet.published[0].setup
    assert setup is not None and [s.name for s in setup.steps] == ["a", "b"]


def test_an_involuntary_restart_rides_the_state_and_nothing_else(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # "Nothing — derive it from state": the restart facts are ``Environment`` fields, so the frame
    # the restart produces is an ordinary state frame carrying them. The controller runs no restart
    # gate of its own and puts nothing on the notification channel — the bot watches the count move
    # and renders the reason it already holds (V07/V20).
    rec, cache, wsc, _hub, fleet = _reconciler(config, settings, metadata_store)
    write_env(metadata_store, "t-11", "pvginkel/DA", op=EnvOp.create)
    seed_worker_status(wsc, "t-11", tunnel_state="inactive")
    cache.set_pod("t-11", _ready_pod())
    rec.baseline()
    fleet.published.clear()

    cache.set_pod("t-11", _restarted_pod(restart_count=1))
    seed_worker_status(wsc, "t-11", tunnel_state="active")  # another field moves on the same pass
    rec.reconcile("t-11")

    assert len(fleet.published) == 1  # one frame, carrying both facts
    frame = fleet.published[0]
    assert frame.status is EnvStatus.running
    assert frame.capabilities.code_tunnel.state == TunnelState.active
    pod = frame.pod
    assert pod is not None
    assert (pod.restart_count, pod.restart_reason, pod.restart_exit_code) == (1, "OOMKilled", 137)
    assert fleet.notifications == []


# --- last_env_activity: "now" moves no frame (slice 243) -----------------------------------

_RECORDED = datetime(2026, 10, 8, 21, 14, 3, tzinfo=UTC)
_CREATED = datetime(2026, 10, 1, 9, 0, tzinfo=UTC)


def _in_use_env(
    metadata_store: MetadataStore, cache: LiveCache, wsc: WorkerStatusCache, env_id: str
) -> None:
    write_env(metadata_store, env_id, "pvginkel/DA", op=EnvOp.create, created_at=_CREATED)
    cache.set_pod(env_id, _ready_pod())
    seed_worker_status(wsc, env_id, in_use=True)


def test_an_env_staying_in_use_rides_no_frame_however_often_it_is_reconciled(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # In use, every projection carries its own instant, so the hubs' whole-projection gate would
    # let each one through. The reconciler holds them back before either hub — repeat reconciles
    # and a watch resync's baseline alike — so a frame never goes out because time passed.
    rec, cache, wsc, hub, fleet = _reconciler(config, settings, metadata_store)
    _in_use_env(metadata_store, cache, wsc, "u-1")

    rec.reconcile("u-1")
    rec.reconcile("u-1")
    rec.baseline()
    seed_worker_status(wsc, "u-1", in_use=True)  # a pull that changed nothing
    rec.reconcile("u-1")

    assert len(fleet.handed) == 1
    assert len(hub.published) == 1
    assert len(fleet.published) == 1
    assert fleet.published[0].last_env_activity is not None


def test_a_baseline_before_any_reconcile_seeds_the_in_use_gate(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    rec, cache, wsc, _hub, fleet = _reconciler(config, settings, metadata_store)
    _in_use_env(metadata_store, cache, wsc, "u-2")

    rec.baseline()
    rec.reconcile("u-2")

    assert len(fleet.published) == 1


def test_another_field_moving_while_in_use_rides_a_frame_with_a_fresh_instant(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    rec, cache, wsc, _hub, fleet = _reconciler(config, settings, metadata_store)
    _in_use_env(metadata_store, cache, wsc, "u-3")
    rec.reconcile("u-3")

    seed_worker_status(wsc, "u-3", in_use=True, tunnel_state="active")
    rec.reconcile("u-3")

    first, second = (e.last_env_activity for e in fleet.published)
    assert first is not None and second is not None and first < second
    assert fleet.published[1].capabilities.code_tunnel.state == TunnelState.active


def test_going_out_of_use_and_back_each_ride_a_frame(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # The transitions are what the stream carries: out of use the frame holds the recorded value,
    # back in use it holds the instant again.
    rec, cache, wsc, _hub, fleet = _reconciler(config, settings, metadata_store)
    _in_use_env(metadata_store, cache, wsc, "u-4")
    rec.reconcile("u-4")

    metadata_store.record_activity("u-4", _RECORDED)
    seed_worker_status(wsc, "u-4", in_use=False)
    rec.reconcile("u-4")
    seed_worker_status(wsc, "u-4", in_use=True)
    rec.reconcile("u-4")

    stamps = [e.last_env_activity for e in fleet.published]
    assert len(stamps) == 3
    assert stamps[1] == _RECORDED
    assert stamps[2] is not None and stamps[2] > _RECORDED


def test_the_recorded_value_moving_out_of_use_rides_a_frame(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    rec, cache, _wsc, _hub, fleet = _reconciler(config, settings, metadata_store)
    write_env(metadata_store, "u-5", "pvginkel/DA", op=EnvOp.stop)
    rec.reconcile("u-5")

    metadata_store.record_activity("u-5", _RECORDED)
    rec.reconcile("u-5")
    rec.reconcile("u-5")

    assert [e.last_env_activity for e in fleet.published] == [None, _RECORDED]


@pytest.mark.parametrize("departure", ["forget", "vanish"])
def test_an_env_forgotten_while_in_use_is_handed_over_afresh(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore, departure: str
) -> None:
    # Both vanish paths drop the hubs' gates, so they drop the reconciler's memory with them: an
    # env projected again after a departure reaches both hubs rather than being held back against
    # a projection neither hub still holds.
    rec, cache, wsc, hub, fleet = _reconciler(config, settings, metadata_store)
    _in_use_env(metadata_store, cache, wsc, "u-6")
    rec.reconcile("u-6")

    if departure == "forget":
        rec.forget("u-6")
    else:
        shutil.rmtree(metadata_store.env_dir("u-6"))
        rec.reconcile("u-6")
        write_env(metadata_store, "u-6", "pvginkel/DA", op=EnvOp.create, created_at=_CREATED)
    rec.reconcile("u-6")

    assert len(hub.published) == 2
    assert len(fleet.published) == 2


def test_the_baseline_seeds_the_fleet_streams_change_gate(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # The fleet stream carries no connect snapshot, so what the baseline buys it is its gate: every
    # env is seeded before the socket opens (the lifespan warms the watch ahead of it), which is
    # what keeps the first post-startup reconcile of an unmoved env off the wire.
    rec, cache, _wsc, _hub, fleet = _reconciler(config, settings, metadata_store)
    write_env(metadata_store, "g-1", "pvginkel/DA", op=EnvOp.create)
    write_env(metadata_store, "g-2", "pvginkel/DA", op=EnvOp.create)
    cache.set_pod("g-1", _ready_pod())

    rec.baseline()
    assert sorted(e.env_id for e in fleet.published) == ["g-1", "g-2"]
    fleet.published.clear()

    rec.reconcile("g-1")  # a controller restart re-walking an env that has not moved

    assert fleet.published == []


def test_both_vanish_paths_reach_the_fleet_stream(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # The two ways an env leaves: a reconcile whose projection is gone, and the delete path's own
    # forget. Each must forget the env in the fleet hub, which is what turns into the departure
    # frame.
    rec, _cache, _wsc, _hub, fleet = _reconciler(config, settings, metadata_store)
    write_env(metadata_store, "v-1", "pvginkel/DA", op=EnvOp.create)
    write_env(metadata_store, "v-2", "pvginkel/DA", op=EnvOp.create)
    rec.reconcile("v-1")
    rec.reconcile("v-2")

    shutil.rmtree(metadata_store.env_dir("v-1"))
    rec.reconcile("v-1")
    rec.forget("v-2")

    assert fleet.forgotten == ["v-1", "v-2"]


# --- the vanish arm confirms the record is gone before announcing it (slice 190) ----------


def test_a_record_that_is_there_but_unreadable_announces_no_departure(
    config: ControllerConfig,
    settings: Settings,
    metadata_store: MetadataStore,
    caplog: pytest.LogCaptureFixture,
) -> None:
    # The card's reproduction (#740): one env's metadata.json faults for the duration of a single
    # reconcile while the record is on disk. `get` answers None for that exactly as it does for a
    # deleted env, and this arm used to trust it — putting `gone` on every subscriber of a live env
    # and dropping the fleet gate with it, so nothing republished the env until the watch's 300s
    # replay. The confirmation is what tells the two apart.
    caplog.set_level(logging.ERROR)

    async def scenario() -> None:
        rec, cache, _wsc, hub, fleet = _reconciler(config, settings, metadata_store)
        write_env(metadata_store, "eio-1", "pvginkel/DA", op=EnvOp.create)
        rec.reconcile("eio-1")
        stream = await fleet.open("bot")

        path = metadata_store.metadata_path("eio-1")
        path.chmod(0o000)
        rec.reconcile("eio-1")
        path.chmod(0o644)

        assert (hub.forgotten, fleet.forgotten) == ([], [])
        assert metadata_store.read("eio-1") is not None
        logged = "\n".join(r.getMessage() for r in caplog.records if r.levelno >= logging.ERROR)
        assert "eio-1" in logged and "announcing a departure" in logged

        # The env is still the subscriber's and still gated: the next real change rides one `state`
        # frame, and it is the FIRST frame after the fault — so no departure preceded it.
        cache.set_pod("eio-1", _ready_pod())
        rec.reconcile("eio-1")
        assert (await anext(stream)).startswith(b"event: state")
        await stream.aclose()

    asyncio.run(scenario())


def test_an_unreadable_record_still_departs_once_it_is_really_gone(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # The confirmation is not a grace period: no absence counter and no retry, so the reconcile that
    # first sees the folder gone is the one that forgets it on both hubs — even for an env whose
    # previous reconcile was held back by a read fault.
    rec, _cache, _wsc, hub, fleet = _reconciler(config, settings, metadata_store)
    write_env(metadata_store, "eio-2", "pvginkel/DA", op=EnvOp.create)
    rec.reconcile("eio-2")

    path = metadata_store.metadata_path("eio-2")
    path.chmod(0o000)
    rec.reconcile("eio-2")
    path.chmod(0o644)
    shutil.rmtree(metadata_store.env_dir("eio-2"))
    rec.reconcile("eio-2")

    assert (hub.forgotten, fleet.forgotten) == (["eio-2"], ["eio-2"])


# --- the session channel this chokepoint feeds beside the projection (slice 189) ---------


def test_the_session_set_the_worker_reported_reaches_the_fleet_stream(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # One chokepoint, two env-keyed channels: the set is derived from the same worker-status cache
    # entry the projection reads and published beside it, so the poke → /status pull → reconcile
    # chain the controller already runs is the whole feed. No poller and no session read of its own.
    rec, cache, wsc, _hub, fleet = _reconciler(config, settings, metadata_store)
    write_env(metadata_store, "sx-1", "pvginkel/DA", op=EnvOp.create)
    cache.set_pod("sx-1", _ready_pod())
    seed_worker_status(wsc, "sx-1", sessions=[session_view("claude")])
    rec.reconcile("sx-1")

    seed_worker_status(
        wsc,
        "sx-1",
        sessions=[
            session_view("claude"),
            session_view("batch-1", mode=SessionMode.headless),
        ],
    )
    rec.reconcile("sx-1")

    assert fleet.session_sets == [
        ("sx-1", ["claude"]),
        ("sx-1", ["claude", "batch-1"]),
    ]


def test_a_turn_boundary_moves_the_session_set_and_not_the_projection(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # V17 — the reason the set rides its own frame: a Claude turn retitles a session, and the env's
    # projection must not move for it, or every subscriber re-renders that env's card on every turn.
    rec, cache, wsc, _hub, fleet = _reconciler(config, settings, metadata_store)
    write_env(metadata_store, "sx-2", "pvginkel/DA", op=EnvOp.create)
    cache.set_pod("sx-2", _ready_pod())
    seed_worker_status(wsc, "sx-2", sessions=[session_view("claude", title="Reading the plan")])
    rec.reconcile("sx-2")
    fleet.published.clear()
    fleet.session_sets.clear()

    seed_worker_status(wsc, "sx-2", sessions=[session_view("claude", title="Writing the patch")])
    rec.reconcile("sx-2")

    assert fleet.published == []  # the projection stood still: no state frame
    assert fleet.session_sets == [("sx-2", ["claude"])]  # …and the set rode one


def test_an_env_with_no_worker_status_publishes_an_empty_set(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # A stopped or unreachable env holds no cache entry, and an empty set is a fact rather than
    # silence: it is what tells a subscriber the env has no sessions.
    rec, _cache, _wsc, _hub, fleet = _reconciler(config, settings, metadata_store)
    write_env(metadata_store, "sx-3", "pvginkel/DA", op=EnvOp.create)

    rec.reconcile("sx-3")

    assert fleet.session_sets == [("sx-3", [])]


def test_a_stopped_envs_frame_carries_the_workers_own_registry(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # Slice 217: the frame for an env whose worker is gone carries the rows its next boot restores
    # — the tmux set off the share — rather than nothing, and rather than a snapshot promising
    # headless rows that never come back.
    rec, _cache, _wsc, _hub, fleet = _reconciler(config, settings, metadata_store)
    write_env(metadata_store, "sx-4", "pvginkel/DA", op=EnvOp.stop)
    write_session_registry(
        metadata_store, "sx-4", [session_entry("claude"), session_entry("claude-2")]
    )

    rec.reconcile("sx-4")

    assert fleet.session_sets == [("sx-4", ["claude", "claude-2"])]


def test_publishing_the_session_set_takes_no_metadata_write(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # This derive runs under the reconciler's own lock, and a metadata WRITE taken under it closes
    # the ordering edge ``metadata.py`` keeps open by holding its read path lock-free. Since slice
    # 217 the no-entry branch reads the worker's registry here, which is lock-free for the same
    # reason and writes nothing either.
    rec, cache, wsc, _hub, _fleet = _reconciler(config, settings, metadata_store)
    write_env(metadata_store, "sx-5", "pvginkel/DA", op=EnvOp.create)
    cache.set_pod("sx-5", _ready_pod())
    seed_worker_status(wsc, "sx-5", sessions=[session_view("claude")])
    before = metadata_store.metadata_path("sx-5").read_bytes()

    rec.reconcile("sx-5")
    rec.baseline()

    assert metadata_store.metadata_path("sx-5").read_bytes() == before


def test_the_baseline_seeds_the_session_channels_gate_for_every_env(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # The gate the baseline seeds is also the connect seed, so this pass is what makes a subscriber
    # attaching after startup know every env's set — and what keeps the first post-startup reconcile
    # of an env whose sessions have not moved off the wire.
    rec, cache, wsc, _hub, fleet = _reconciler(config, settings, metadata_store)
    write_env(metadata_store, "sy-1", "pvginkel/DA", op=EnvOp.create)
    write_env(metadata_store, "sy-2", "pvginkel/DA", op=EnvOp.create)
    cache.set_pod("sy-1", _ready_pod())
    seed_worker_status(wsc, "sy-1", sessions=[session_view("claude")])

    rec.baseline()
    assert sorted(fleet.session_sets) == [("sy-1", ["claude"]), ("sy-2", [])]
    fleet.session_sets.clear()

    rec.reconcile("sy-1")  # nothing moved
    assert fleet.session_sets == []


def test_a_departed_env_takes_its_session_gate_with_it(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # The departure is one frame on the state channel and the end of both: the same env-id coming
    # back is announced afresh rather than suppressed against the gone env's set.
    rec, cache, wsc, _hub, fleet = _reconciler(config, settings, metadata_store)
    write_env(metadata_store, "sz-1", "pvginkel/DA", op=EnvOp.create)
    cache.set_pod("sz-1", _ready_pod())
    seed_worker_status(wsc, "sz-1", sessions=[session_view("claude")])
    rec.reconcile("sz-1")

    shutil.rmtree(metadata_store.env_dir("sz-1"))
    rec.reconcile("sz-1")
    write_env(metadata_store, "sz-1", "pvginkel/DA", op=EnvOp.create)
    rec.reconcile("sz-1")

    assert fleet.forgotten == ["sz-1"]
    assert fleet.session_sets == [("sz-1", ["claude"]), ("sz-1", ["claude"])]


def test_an_agent_notification_reaches_the_fleet_streams_notification_channel(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # The producer stays where it is; what changes is where its output goes. The forward hands the
    # message to the fleet hub verbatim — env-id and text, no display name and no projection, since
    # a client of that stream holds the env already.
    rec, cache, _wsc, _hub, fleet = _reconciler(config, settings, metadata_store)
    write_env(metadata_store, "n-1", "pvginkel/DA", op=EnvOp.create)
    metadata_store.set_name("n-1", "My Env")
    cache.set_pod("n-1", _ready_pod())
    rec.baseline()

    published = list(fleet.published)
    rec.publish_agent_notification("n-1", "hello <b>world</b>")

    assert fleet.notifications == [("n-1", "hello <b>world</b>")]
    # A notification is not a state change: the state channel does not move for it.
    assert fleet.published == published


# --- the poison-record repair's own publish (slice 063) ---------------------------------


def test_a_read_that_reconciles_nothing_publishes_the_repair_to_both_streams(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # THE case this exception exists for. A corrupt record is repaired at the READ, and the reads
    # that meet one are mostly the lifecycle services' own — which reconcile nothing afterwards, so
    # without the repair pushing for itself the env would sit stale on both streams until something
    # unrelated moved it. Here nothing else runs at all: one store read, one frame per stream.
    #
    # BOTH hubs, because a repaired record is a state change like any other: the client on this
    # env's own stream (D216) has no second way to learn its env quarantined a poison record. No
    # subscriber attaches here, so ``_last`` takes no cold-path seed from ``_attach`` and an entry
    # there is proof this publish ran.
    fleet = RecordingFleetHub(metadata_store.root)
    ctx = make_context(config, settings, metadata_store, fleet_hub=fleet)
    write_corrupt_env(metadata_store, "e-poison")

    assert ctx.store.get("e-poison") is not None

    assert [(e.env_id, e.status) for e in fleet.published] == [("e-poison", EnvStatus.error)]
    assert QUARANTINE_FILENAME in (fleet.published[0].issues[0].detail or "")
    per_env = ctx.env_state_hub._last["e-poison"]
    assert per_env.status is EnvStatus.error
    assert QUARANTINE_FILENAME in (per_env.issues[0].detail or "")


def test_the_repair_publishes_once_per_corruption_not_once_per_read(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # The repair happens once — the record is valid afterwards — so no number of READERS multiplies
    # the announcement, however many of them the projection and the dead-weight index build take.
    fleet = RecordingFleetHub(metadata_store.root)
    ctx = make_context(config, settings, metadata_store, fleet_hub=fleet)
    write_corrupt_env(metadata_store, "e-poison")

    assert ctx.store.get("e-poison") is not None
    ctx.store.list()

    assert [e.env_id for e in fleet.published] == ["e-poison"]


def test_the_startup_baseline_skips_an_unreadable_record_without_forgetting_it(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # The baseline gains `list`'s discrimination for free and needs no guard of its own: it only
    # ever publishes present envs. A record that faults is under-published for this pass — the env
    # keeps both gates, nothing forgets it, and its next reconcile publishes it.
    rec, _cache, _wsc, hub, fleet = _reconciler(config, settings, metadata_store)
    write_env(metadata_store, "e-ok", "pvginkel/DA", manifest=SAMPLE_MANIFEST)
    write_env(metadata_store, "e-eio", "pvginkel/B", manifest=SAMPLE_MANIFEST)

    path = metadata_store.metadata_path("e-eio")
    path.chmod(0o000)
    try:
        rec.baseline()
    finally:
        path.chmod(0o600)

    assert [e.env_id for e in fleet.published] == ["e-ok"]
    assert fleet.forgotten == [] and hub.forgotten == []

    rec.baseline()
    assert sorted(e.env_id for e in fleet.published) == ["e-eio", "e-ok"]


def test_the_startup_baseline_publishes_a_record_it_repaired(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # The same exception driven through the startup path, end to end: watch.start() → on_synced →
    # baseline, with a poison record among the envs it walks. The env reaches its subscribers as
    # `error`, carrying the quarantine detail, rather than being repaired in silence.
    fleet = RecordingFleetHub(metadata_store.root)
    ctx = make_context(config, settings, metadata_store, fleet_hub=fleet)
    write_env(metadata_store, "e-ok", "pvginkel/DA", manifest=SAMPLE_MANIFEST)
    write_corrupt_env(metadata_store, "e-poison")

    # Pre-arm the stop flag, then start(). The synchronous half runs in full (resync → on_synced);
    # the three threads start() still spawns read the set flag on their first check and exit
    # without opening a stream, so no replayed reconcile can race the assertions.
    ctx.watch.stop()
    ctx.watch.start()

    poison = [e for e in fleet.published if e.env_id == "e-poison"]
    assert [e.status for e in poison] == [EnvStatus.error]
    assert QUARANTINE_FILENAME in (poison[0].issues[0].detail or "")


def test_a_mid_life_corruption_publishes_the_repaired_projection_once(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # A record that goes poison while the process is up is met by a reconcile, so two publishes are
    # attempted for the one fault — the repair's own (the exception that carries the read-only
    # paths) and the reconcile that derived the same projection around it. They are the same
    # ``Environment``, so the hub's gate collapses them to ONE frame, and the record is valid
    # afterwards, so the reconcile after that is quiet.
    rec, _cache, _wsc, _hub, fleet = _reconciler(config, settings, metadata_store)
    metadata_store.on_quarantine = rec.publish_repaired  # the wiring both roots make
    write_env(metadata_store, "e-1", "pvginkel/A", manifest=SAMPLE_MANIFEST)
    rec.reconcile("e-1")  # the healthy projection
    fleet.published.clear()

    write_corrupt_env(metadata_store, "e-1")
    rec.reconcile("e-1")
    repaired = list(fleet.published)
    rec.reconcile("e-1")

    assert [e.status for e in repaired] == [EnvStatus.error]
    assert fleet.published == repaired  # the reconcile after the repair is quiet


# --- reconcile is ONE atomic unit, and the lock edge it opens is one-way (slice 063) ----


class ParkingStore:
    """An ``EnvironmentStore``-shaped stub whose FIRST ``project`` parks the calling thread inside
    the derive and then hands back the STALE snapshot; every later ``project`` returns the fresh
    one.

    Two REAL threads, deliberately: the reconciler's ``_lock`` is a plain non-reentrant
    ``threading.Lock``, so a same-thread re-entrant hook (a nested reconcile fired from inside
    ``project``) would deadlock rather than reproduce the interleaving under test."""

    def __init__(self, stale: Projection, fresh: Projection) -> None:
        self._stale = stale
        self._fresh = fresh
        self._calls = 0
        self._calls_lock = threading.Lock()
        self.parked = threading.Event()
        self.release = threading.Event()

    def project(self, _env_id: str) -> Projection:
        with self._calls_lock:
            self._calls += 1
            first = self._calls == 1
        if not first:
            return self._fresh
        self.parked.set()
        assert self.release.wait(5), "the parked derive was never released"
        return self._stale

    def sessions(self, _env_id: str) -> list[SessionView]:
        return []


def test_a_stale_snapshot_can_never_publish_after_a_newer_one(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # R4: derive and publish are ONE unit. Two threads reconcile the same env — the first parked
    # inside its derive holding the `provisioning` snapshot, the second running a complete reconcile
    # off the `running` one. With the derive outside the lock the parked thread wakes and publishes
    # `provisioning` AFTER `running`, leaving both hubs' change gates resting on the stale
    # projection — so the card is left wrong and the controller then stays quiet about it.
    write_env(metadata_store, "e-1", "pvginkel/DA", op=EnvOp.create)
    cache = LiveCache()
    real = make_store(config, settings, metadata_store, cache, WorkerStatusCache())
    provisioning = real.project("e-1")
    cache.set_pod("e-1", _ready_pod())
    running = real.project("e-1")
    assert provisioning is not None and running is not None
    statuses = (provisioning.environment.status, running.environment.status)
    assert statuses == (EnvStatus.provisioning, EnvStatus.running)

    store = ParkingStore(provisioning, running)
    fleet = RecordingFleetHub(metadata_store.root)
    rec = ChangeReconciler(store, EnvStateHub(real.get), fleet)  # type: ignore[arg-type]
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
        # Asserting it here — not only on the published order — is what makes the test fail on the
        # interleaving rather than on a lucky schedule.
        assert not fresh_done.wait(0.3), (
            "the second reconcile ran while the first was still deriving"
        )
    finally:
        store.release.set()  # a failed assertion must unpark the thread, never hang it
    for thread in (stale, fresh):
        thread.join(timeout=10)
        assert not thread.is_alive(), f"{thread.name} did not finish — the reconciler deadlocked"

    assert [e.status for e in fleet.published] == [EnvStatus.provisioning, EnvStatus.running]
    assert fleet._last["e-1"].status is EnvStatus.running  # …and the newer state is the gate's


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
    # The acyclicity invariant the atomic reconcile rests on. The reconciler lock sits above the
    # per-env metadata lock (the derive is inside it, and the poison-record repair takes that lock),
    # so the edge is safe only while it runs ONE WAY: nothing may enter `reconcile` already holding
    # an env lock. Driven over all THREE holders outside the store — the pod-alive stamp and the
    # departure record through the composed change hook that wires them ahead of the reconciler, and
    # the upgrade roll's failure recorder — each asserted to have really run, so the test cannot
    # pass by never reaching the lock at all.
    meta = LockTrackingStore(tmp_path / "zfs")
    entries: list[list[str]] = []
    reconcile = ChangeReconciler.reconcile

    def watched(self: ChangeReconciler, env_id: str) -> None:
        entries.append(list(meta.held_here()))
        reconcile(self, env_id)

    monkeypatch.setattr(ChangeReconciler, "reconcile", watched)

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
