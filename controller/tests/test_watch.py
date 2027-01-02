from __future__ import annotations

import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import replace
from types import SimpleNamespace
from typing import Any

import pytest

from kubecoder_contracts import EnvStatus
from kubecoder_controller.config import ControllerConfig, Settings
from kubecoder_controller.constants import (
    DEPLOYMENT_ID_ANNOTATION,
    LABEL_ENV_ID,
    LABEL_FRONT_SERVICE,
    LABEL_MANAGED_BY,
    MANAGED_BY,
)
from kubecoder_controller.k8s import K8sClient
from kubecoder_controller.live import LiveCache
from kubecoder_controller.metadata import EnvOp, MetadataStore
from kubecoder_controller.own_address import OwnAddress
from kubecoder_controller.watch import (
    STALENESS_DEADLINE_SECONDS,
    WATCH_REQUEST_TIMEOUT_SECONDS,
    WATCH_TIMEOUT_SECONDS,
    WatchLoop,
    env_id_of,
)

from . import conftest
from .conftest import (
    SAMPLE_CONFIG,
    SAMPLE_MANIFEST,
    FakeCoreV1,
    RecordingFleetHub,
    assert_no_watch_thread_leaked,
    live_watch_threads,
    make_context,
    parked_watch,
    seed_pod,
    watch_thread_leak_guard,
    write_env,
)


def _pod(env_id: str, *, ready: bool = True, phase: str = "Running") -> dict:
    return {
        "metadata": {"labels": {LABEL_MANAGED_BY: MANAGED_BY, LABEL_ENV_ID: env_id}},
        "status": {
            "phase": phase,
            "conditions": [{"type": "Ready", "status": "True" if ready else "False"}],
            "container_statuses": [{"restart_count": 2}],
        },
        "spec": {"node_name": "srvk8s4"},
    }


def _stamped(pod: dict, deployment_id: str) -> dict:
    """The pod as the composer applied it under ``deployment_id`` (slice 083)."""
    pod["metadata"]["annotations"] = {DEPLOYMENT_ID_ANNOTATION: deployment_id}
    return pod


def _service(env_id: str) -> dict:
    return {
        "metadata": {
            "name": env_id,
            "labels": {LABEL_MANAGED_BY: MANAGED_BY, LABEL_ENV_ID: env_id},
        },
        "status": {"load_balancer": {"ingress": [{"ip": "10.2.1.9"}]}},
    }


def test_env_id_of_dict_and_object() -> None:
    assert env_id_of(_pod("e1")) == "e1"
    obj = SimpleNamespace(metadata=SimpleNamespace(labels={LABEL_ENV_ID: "e2"}))
    assert env_id_of(obj) == "e2"
    assert env_id_of(SimpleNamespace(metadata=None)) is None


def test_resync_populates_cache() -> None:
    core = FakeCoreV1(pods=[_pod("e1")], services=[_service("e1")])
    cache = LiveCache()
    loop = WatchLoop(K8sClient("ns", core, None), cache)
    loop.resync()
    pod = cache.get_pod("e1")
    assert pod is not None and pod.ready and pod.node_name == "srvk8s4" and pod.restart_count == 2
    svc = cache.get_service("e1")
    assert svc is not None and svc.load_balancer_ip == "10.2.1.9"


def test_on_event_updates_and_deletes() -> None:
    cache = LiveCache()
    loop = WatchLoop(K8sClient("ns", FakeCoreV1(), None), cache)

    loop.on_event("pods", {"type": "ADDED", "object": _pod("e1", ready=False, phase="Pending")})
    assert cache.get_pod("e1").ready is False

    loop.on_event("pods", {"type": "MODIFIED", "object": _pod("e1")})
    assert cache.get_pod("e1").ready is True

    loop.on_event("services", {"type": "ADDED", "object": _service("e1")})
    assert cache.get_service("e1").load_balancer_ip == "10.2.1.9"

    loop.on_event("pods", {"type": "DELETED", "object": _pod("e1")})
    assert cache.get_pod("e1") is None
    assert cache.get_service("e1") is not None  # service survives a pod delete (stopped env)


@pytest.mark.parametrize(
    ("ingress", "first", "ipv4"),
    [
        ([{"ip": "192.0.2.37"}], "192.0.2.37", "192.0.2.37"),
        ([{"ip": "192.0.2.37"}, {"ip": "2001:db8::37"}], "192.0.2.37", "192.0.2.37"),
        ([{"ip": "2001:db8::37"}, {"ip": "192.0.2.37"}], "2001:db8::37", "192.0.2.37"),
        ([{"ip": "2001:db8::37"}], "2001:db8::37", None),
        ([{"hostname": "lb.example.com"}, {"ip": "192.0.2.37"}], None, "192.0.2.37"),
    ],
)
def test_the_ipv4_address_is_found_in_whatever_order_the_load_balancer_gives_them(
    ingress: list[dict], first: str | None, ipv4: str | None
) -> None:
    # The address a link can carry, beside the first one whatever its family, which is the one the
    # read model has always reported.
    obj = _service("e1")
    obj["status"]["load_balancer"]["ingress"] = ingress
    cache = LiveCache()
    loop = WatchLoop(K8sClient("ns", FakeCoreV1(), None), cache)
    loop.on_event("services", {"type": "ADDED", "object": obj})
    service = cache.get_service("e1")
    assert service is not None
    assert (service.load_balancer_ip, service.ipv4) == (first, ipv4)


def test_on_event_ignores_unlabelled() -> None:
    cache = LiveCache()
    loop = WatchLoop(K8sClient("ns", FakeCoreV1(), None), cache)
    loop.on_event("pods", {"type": "ADDED", "object": {"metadata": {}}})
    assert cache.env_ids() == set()


# --- Concern A: timeout / freshness / resync-replay / crash-only (slice 007) -----------
#
# NEW scaffolding (M-1): a scripted fake Watch (the injected watch_factory), a fake clock,
# and an exit_fn recorder — none of which existed before this slice. _run has no existing
# coverage; these drive it (and the directly-callable _resync_and_replay) through the fakes.


class FakeStream:
    """A scripted ``Watch`` stand-in: ``.stream`` records its kwargs, yields a fixed list of
    events, then either returns cleanly or raises ``raise_after``."""

    def __init__(
        self, events: list[dict] | None = None, raise_after: Exception | None = None
    ) -> None:
        self._events = events or []
        self._raise_after = raise_after
        self.stream_kwargs: dict[str, Any] = {}
        self.stop_calls = 0

    def stream(self, _list_fn: Any, _namespace: str, **kwargs: Any):
        self.stream_kwargs = kwargs
        yield from self._events
        if self._raise_after is not None:
            raise self._raise_after

    def stop(self) -> None:
        self.stop_calls += 1


class FakeClock:
    def __init__(self, start: float = 1000.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


def test_stream_uses_client_request_timeout_above_server_timeout() -> None:
    # CT-01 (TS-01-01): a client-side request timeout strictly greater than the server timeout.
    fake = FakeStream(events=[])
    core = FakeCoreV1()
    loop = WatchLoop(K8sClient("ns", core, None), LiveCache(), watch_factory=lambda: fake)

    # Capture the kwargs the moment stream() is invoked, then stop the loop so _run returns.
    original_stream = fake.stream

    def stopping_stream(*args: Any, **kwargs: Any):
        loop._stop.set()
        yield from original_stream(*args, **kwargs)

    fake.stream = stopping_stream  # type: ignore[method-assign]
    loop._run("pods")

    assert fake.stream_kwargs["_request_timeout"] == WATCH_TIMEOUT_SECONDS + 30
    assert fake.stream_kwargs["_request_timeout"] == WATCH_REQUEST_TIMEOUT_SECONDS
    assert fake.stream_kwargs["_request_timeout"] > WATCH_TIMEOUT_SECONDS
    assert fake.stream_kwargs["timeout_seconds"] == WATCH_TIMEOUT_SECONDS


def test_fresh_thread_reads_healthy() -> None:
    # CT-02 (TS-01-02): just-resynced thread within the deadline reads healthy.
    clock = FakeClock()
    core = FakeCoreV1(pods=[_pod("e1")], services=[_service("e1")])
    loop = WatchLoop(K8sClient("ns", core, None), LiveCache(), clock=clock)
    with parked_watch(loop):
        loop.start()
        assert loop.is_alive() is True


def test_stale_thread_reads_unhealthy() -> None:
    # CT-02 (TS-01-03): running-but-stale (clock advanced past the deadline) reads unhealthy.
    clock = FakeClock()
    core = FakeCoreV1(pods=[_pod("e1")], services=[_service("e1")])
    loop = WatchLoop(K8sClient("ns", core, None), LiveCache(), clock=clock)
    with parked_watch(loop):
        loop.start()
        clock.advance(STALENESS_DEADLINE_SECONDS + 1)
        assert loop.is_alive() is False


def test_dead_thread_reads_unhealthy() -> None:
    # CT-02 (TS-01-04): a dead thread reads unhealthy regardless of last-activity time.
    clock = FakeClock()
    loop = WatchLoop(K8sClient("ns", FakeCoreV1(), None), LiveCache(), clock=clock)
    loop._synced.set()
    loop._mark_all_fresh()
    dead = threading.Thread(target=lambda: None, name="watch-pods")
    dead.start()
    dead.join()  # finished → is_alive() False
    loop._threads = [dead]
    assert loop.is_alive() is False


def test_clean_stream_end_resync_removes_vanished_entry() -> None:
    # CT-05 (TS-01-05): a clean stream end (no exception) resyncs; a vanished pod is dropped by
    # relist+replace. Drive _run once: the factory ends the loop after one clean stream.
    core = FakeCoreV1(pods=[_pod("e1")], services=[])
    cache = LiveCache()
    loop = WatchLoop(
        K8sClient("ns", core, None), cache, watch_factory=lambda: FakeStream(events=[])
    )
    loop.resync()
    assert cache.get_pod("e1") is not None

    # The pod vanishes from the cluster during the (clean) stream gap.
    core.pods = []

    # First factory call returns a clean-ending stream (its resync runs because _stop is not
    # yet set); the second call stops the loop so _run returns after exactly one clean end.
    calls = {"n": 0}

    def factory() -> FakeStream:
        calls["n"] += 1
        if calls["n"] >= 2:
            loop._stop.set()
        return FakeStream(events=[])

    loop._watch_factory = factory
    loop._run("pods")  # clean stream end → _resync_and_replay → vanished pod dropped

    assert calls["n"] == 2  # one clean iteration, then the loop guard stopped it
    assert cache.get_pod("e1") is None


def test_clean_reconnect_replays_on_change_for_transition() -> None:
    # CT-06 (TS-01-06): a transition during a clean-reconnect gap still emits via replay.
    core = FakeCoreV1(pods=[_pod("e1", ready=False, phase="Pending")], services=[])
    cache = LiveCache()
    changed: list[str] = []
    loop = WatchLoop(
        K8sClient("ns", core, None),
        cache,
        on_change=changed.append,
        watch_factory=lambda: FakeStream(events=[]),
    )
    loop.resync()
    # During the gap the pod becomes ready (a running transition).
    core.pods = [_pod("e1", ready=True)]
    loop._resync_and_replay("pods")

    assert "e1" in changed
    assert cache.get_pod("e1").ready is True


def test_watchdog_exits_on_stale_thread() -> None:
    # CT-04 (TS-01-07): a stale thread (clock advanced) → exit_fn(99), without terminating us.
    clock = FakeClock()
    codes: list[int] = []
    core = FakeCoreV1(pods=[_pod("e1")], services=[_service("e1")])
    loop = WatchLoop(K8sClient("ns", core, None), LiveCache(), clock=clock, exit_fn=codes.append)
    with parked_watch(loop):
        loop.start()
        clock.advance(STALENESS_DEADLINE_SECONDS + 1)
        loop._check_watchdog()
        assert codes == [99]


def test_watchdog_exits_on_dead_thread() -> None:
    # CT-04 (TS-01-07): a dead thread → exit_fn(99) even when last-activity is fresh.
    clock = FakeClock()
    codes: list[int] = []
    loop = WatchLoop(
        K8sClient("ns", FakeCoreV1(), None), LiveCache(), clock=clock, exit_fn=codes.append
    )
    loop._synced.set()
    loop._mark_all_fresh()
    dead = threading.Thread(target=lambda: None, name="watch-pods")
    dead.start()
    dead.join()
    loop._threads = [dead]
    loop._check_watchdog()
    assert codes == [99]


def test_watchdog_does_not_exit_on_fresh_thread() -> None:
    # CT-04 (TS-01-08): no false positive on a fresh, alive thread.
    clock = FakeClock()
    codes: list[int] = []
    core = FakeCoreV1(pods=[_pod("e1")], services=[_service("e1")])
    loop = WatchLoop(K8sClient("ns", core, None), LiveCache(), clock=clock, exit_fn=codes.append)
    with parked_watch(loop):
        loop.start()
        loop._check_watchdog()
        assert codes == []


def test_watchdog_does_not_exit_during_shutdown() -> None:
    # CT-04 (TS-01-08): a stale thread during shutdown (_stop set) does NOT exit.
    clock = FakeClock()
    codes: list[int] = []
    core = FakeCoreV1(pods=[_pod("e1")], services=[_service("e1")])
    loop = WatchLoop(K8sClient("ns", core, None), LiveCache(), clock=clock, exit_fn=codes.append)
    with parked_watch(loop):
        loop.start()
        loop.stop()  # _stop set → graceful shutdown, not a wedge
        clock.advance(STALENESS_DEADLINE_SECONDS + 1)
        loop._check_watchdog()
        assert codes == []


# --- F1 front-Service guard: a front Service must never pollute the main-Service slot ----
# (slice 026; TS-08)


def _front_service(env_id: str, port_name: str = "web") -> dict:
    """An HTTPS-offload front Service: env-id label + the front-service marker, NO LB IP / DNS
    (it is ClusterIP, not the main Service). A distinct object name so it never aliases the main
    Service in the fake's name-keyed list union."""
    return {
        "metadata": {
            "name": f"{env_id}-{port_name}-front",
            "labels": {
                LABEL_MANAGED_BY: MANAGED_BY,
                LABEL_ENV_ID: env_id,
                LABEL_FRONT_SERVICE: port_name,
            },
        },
        "spec": {"type": "ClusterIP"},
    }


def test_front_service_add_modify_does_not_touch_main_slot() -> None:
    # TS-08-01: the main Service is in the cache; a front-Service ADD/MODIFY (same env-id +
    # marker) leaves cache.get_service unchanged (load_balancer_ip survives).
    cache = LiveCache()
    loop = WatchLoop(K8sClient("ns", FakeCoreV1(), None), cache)
    loop.on_event("services", {"type": "ADDED", "object": _service("e1")})
    before = cache.get_service("e1")
    assert before.load_balancer_ip == "10.2.1.9"

    loop.on_event("services", {"type": "ADDED", "object": _front_service("e1")})
    loop.on_event("services", {"type": "MODIFIED", "object": _front_service("e1")})

    assert cache.get_service("e1") == before  # main slot intact


def test_front_service_delete_does_not_wipe_main_slot() -> None:
    # TS-08-02: a front-Service DELETED event must not wipe the env's main-Service slot.
    cache = LiveCache()
    loop = WatchLoop(K8sClient("ns", FakeCoreV1(), None), cache)
    loop.on_event("services", {"type": "ADDED", "object": _service("e1")})

    loop.on_event("services", {"type": "DELETED", "object": _front_service("e1")})

    svc = cache.get_service("e1")
    assert svc is not None and svc.load_balancer_ip == "10.2.1.9"


def test_resync_ignores_front_services_for_main_slot() -> None:
    # TS-08-03: a resync where the namespace lists BOTH a main and a front Service for e1 →
    # cache.get_service reflects the MAIN Service (front ignored for the main slot).
    core = FakeCoreV1(services=[_service("e1"), _front_service("e1")])
    cache = LiveCache()
    loop = WatchLoop(K8sClient("ns", core, None), cache)
    loop.resync()
    svc = cache.get_service("e1")
    assert svc is not None and svc.load_balancer_ip == "10.2.1.9"


def test_front_service_event_does_not_fire_on_change() -> None:
    # TS-08-04: a front-Service event EARLY-RETURNS before both set_service AND _on_change; a
    # main-Service event in the same test DOES fire _on_change (proves the guard is
    # marker-scoped, not a blanket suppression of services events).
    changed: list[str] = []
    cache = LiveCache()
    loop = WatchLoop(K8sClient("ns", FakeCoreV1(), None), cache, on_change=changed.append)

    loop.on_event("services", {"type": "ADDED", "object": _front_service("e1")})
    assert changed == []  # front Service → no _on_change

    loop.on_event("services", {"type": "ADDED", "object": _service("e2")})
    assert changed == ["e2"]  # a real main Service DOES fire _on_change


# --- slice 063: per-kind resync + replay over metadata ∪ cache (test 12) -----------------


def test_a_services_reconnect_does_not_evict_a_pod_from_the_pod_cache() -> None:
    # R5 (test 12): the two streams reconnect independently. A services reconnect that relisted
    # BOTH kinds would replace the pod cache with a snapshot taken at that moment — here an empty
    # one — throwing away the pod its own stream had already delivered.
    core = FakeCoreV1(pods=[], services=[_service("e1")])
    cache = LiveCache()
    loop = WatchLoop(K8sClient("ns", core, None), cache)
    loop.on_event("pods", {"type": "ADDED", "object": _pod("e1")})

    loop._resync_and_replay("services")

    assert cache.get_pod("e1") is not None  # the other kind's newer state survives
    assert cache.get_service("e1") is not None  # its own kind was relisted


def test_a_pods_reconnect_does_not_evict_a_service_from_the_service_cache() -> None:
    # R5 (test 12), the mirror: the clobber runs in both directions, so both are pinned.
    core = FakeCoreV1(pods=[_pod("e1")], services=[])
    cache = LiveCache()
    loop = WatchLoop(K8sClient("ns", core, None), cache)
    loop.on_event("services", {"type": "ADDED", "object": _service("e1")})

    loop._resync_and_replay("pods")

    assert cache.get_service("e1") is not None
    assert cache.get_pod("e1") is not None


def test_a_reconnect_reseeds_only_its_own_kinds_freshness() -> None:
    # The per-kind resync must not drag the other kind's freshness clock forward with it: the
    # watchdog reads them per kind, so a services reconnect that marked "pods" fresh would mask a
    # wedged pods stream indefinitely.
    clock = FakeClock()
    core = FakeCoreV1(pods=[_pod("e1")], services=[_service("e1")])
    loop = WatchLoop(K8sClient("ns", core, None), LiveCache(), clock=clock)
    loop._mark_all_fresh()
    clock.advance(STALENESS_DEADLINE_SECONDS + 1)

    loop._resync_and_replay("services")

    assert loop._is_fresh("services", clock.now) is True
    assert loop._is_fresh("pods", clock.now) is False


def test_the_reconnect_replay_drives_envs_that_are_in_neither_cache() -> None:
    # R6: the replay set is the caches ∪ the durably-known env-ids. An env holding no pod and no
    # Service is invisible to the caches, so cache-only replay would never reconcile it at all.
    core = FakeCoreV1(pods=[_pod("e1")], services=[])
    changed: list[str] = []
    loop = WatchLoop(
        K8sClient("ns", core, None),
        LiveCache(),
        on_change=changed.append,
        known_env_ids=lambda: ["e1", "e-portless"],
    )

    loop._resync_and_replay("pods")

    assert set(changed) == {"e1", "e-portless"}


def test_a_port_less_env_whose_pod_vanished_in_the_gap_reconciles_to_stopped(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # R6 (test 12), end to end through the composed hook: a stopping env that declares no ports has
    # no Service, so once its pod DELETE is missed during a stream gap it sits in neither cache. The
    # relist drops the pod; only the metadata half of the union then carries the env into the replay
    # that derives `stopped` and publishes it. Cache-only, the card stays on `stopping` for ever.
    env_id = "pvginkel-da-abc"
    fleet = RecordingFleetHub(metadata_store.root)
    core = FakeCoreV1()
    ctx = make_context(config, settings, metadata_store, core_v1=core, fleet_hub=fleet)
    write_env(metadata_store, env_id, "pvginkel/DA", op=EnvOp.stop, manifest=SAMPLE_MANIFEST)
    seed_pod(core, env_id)

    # Pre-arm the stop flag, then start(). The synchronous half runs in full (warm both caches +
    # the baseline); the three threads start() still spawns read the set flag on their first check
    # and exit without opening a stream, so none of them can race the assertions.
    ctx.watch.stop()
    ctx.watch.start()
    # The baseline seeds both hubs' change gates with `stopping` — what a client attaching now
    # would already hold from its own fetch.
    assert [(e.env_id, e.status) for e in fleet.published] == [(env_id, EnvStatus.stopping)]
    fleet.published.clear()

    core.pods = []  # the pod goes away during the gap; no event is delivered
    ctx.watch._resync_and_replay("pods")

    assert [(e.env_id, e.status) for e in fleet.published] == [(env_id, EnvStatus.stopped)]


# --- KubeCoder's own Service ------------------------------------------------------------

OWN_SERVICE = "kubecoder-external"


def _own_service(*addresses: str) -> dict:
    """KubeCoder's own Service as its chart makes it: none of the labels an env's objects carry."""
    return {
        "metadata": {"name": OWN_SERVICE},
        "status": {"load_balancer": {"ingress": [{"ip": a} for a in addresses]}},
    }


def _addressless(**overrides: Any) -> ControllerConfig:
    return ControllerConfig.model_validate({**SAMPLE_CONFIG, "externalBaseUrl": "", **overrides})


def test_kubecoders_own_service_is_watched_by_its_name() -> None:
    # The chart puts none of the managed labels on it, so the envs' selector would never match.
    fake = FakeStream()
    own = OwnAddress(_addressless(), OWN_SERVICE)
    loop = WatchLoop(
        K8sClient("ns", FakeCoreV1(), None),
        LiveCache(),
        own_address=own,
        watch_factory=lambda: fake,
    )
    original_stream = fake.stream

    def stopping_stream(*args: Any, **kwargs: Any):
        loop._stop.set()
        yield from original_stream(*args, **kwargs)

    fake.stream = stopping_stream  # type: ignore[method-assign]
    loop._run("own-service")

    assert fake.stream_kwargs["field_selector"] == f"metadata.name={OWN_SERVICE}"
    assert "label_selector" not in fake.stream_kwargs


@pytest.mark.parametrize(
    ("config", "service_name", "why"),
    [
        (_addressless(), None, "no Service is named"),
        (
            _addressless(externalBaseUrl="https://kc.example.com"),
            OWN_SERVICE,
            "the deployment sets an address",
        ),
    ],
)
def test_nobody_looks_at_the_service_where_its_address_is_not_needed(
    config: ControllerConfig, service_name: str | None, why: str
) -> None:
    core = FakeCoreV1()
    core.services_named[OWN_SERVICE] = _own_service("192.0.2.10")
    own = OwnAddress(config, service_name)
    before = own.base_url
    loop = WatchLoop(K8sClient("ns", core, None), LiveCache(), own_address=own)
    with parked_watch(loop):
        loop.start()
        assert [t.name for t in loop._threads] == ["watch-pods", "watch-services"], why
    assert own.base_url == before, why


def test_the_start_reads_kubecoders_own_service_and_survives_one_without_an_address() -> None:
    # The Service is there before the controller and may have its address already, or none yet, or
    # may be missing outright: the watch starts and reads healthy whichever it is.
    for seeded, expected in (
        (_own_service("192.0.2.10"), "http://192.0.2.10"),
        (_own_service("2001:db8::10", "192.0.2.10"), "http://192.0.2.10"),
        (_own_service("2001:db8::10"), None),
        (_own_service(), None),
        (None, None),
    ):
        core = FakeCoreV1()
        if seeded is not None:
            core.services_named[OWN_SERVICE] = seeded
        own = OwnAddress(_addressless(), OWN_SERVICE)
        loop = WatchLoop(K8sClient("ns", core, None), LiveCache(), own_address=own)
        with parked_watch(loop):
            loop.start()
            assert loop.is_alive()
            assert [t.name for t in loop._threads][-1] == "watch-own-service"
        assert own.base_url == expected


def test_a_wedged_own_service_stream_reads_unhealthy() -> None:
    # The third stream is held to the other two's freshness, or a hung one would leave every link on
    # an address KubeCoder no longer has.
    clock = FakeClock()
    own = OwnAddress(_addressless(), OWN_SERVICE)
    loop = WatchLoop(K8sClient("ns", FakeCoreV1(), None), LiveCache(), own_address=own, clock=clock)
    with parked_watch(loop):
        loop.start()
        clock.advance(STALENESS_DEADLINE_SECONDS + 1)
        loop._mark_fresh("pods")
        loop._mark_fresh("services")
        assert loop._unhealthy_kind() == "own-service"
        loop._mark_fresh("own-service")
        assert loop._unhealthy_kind() is None


def test_an_address_that_comes_late_or_changes_reaches_every_env_on_the_stream(
    settings: Settings, metadata_store: MetadataStore
) -> None:
    # Through the composed hook: an env with a pod and one without both carry a link to KubeCoder,
    # and each gets a frame when the address comes, changes or goes. An event that leaves the
    # address alone, as most of a Service's are, pushes nothing and drives nothing.
    fleet = RecordingFleetHub(metadata_store.root)
    core = FakeCoreV1()
    ctx = make_context(
        _addressless(headlampLogsUrl="https://headlamp.example.com/{env_id}"),
        replace(settings, external_service=OWN_SERVICE),
        metadata_store,
        core_v1=core,
        fleet_hub=fleet,
    )
    for env_id, op in (("e-running", EnvOp.start), ("e-stopped", EnvOp.stop)):
        write_env(metadata_store, env_id, "acme/widgets", op=op, manifest=SAMPLE_MANIFEST)
    seed_pod(core, "e-running")
    # Pre-armed, so the warm-up and the baseline run and no stream opens.
    ctx.watch.stop()
    ctx.watch.start()
    assert {env.logs_url for env in fleet.published} == {None}

    def frames(event: str, service: dict) -> dict[str, str | None]:
        fleet.published.clear()
        fleet.handed.clear()
        ctx.watch.on_event("own-service", {"type": event, "object": service})
        return {env.env_id: env.logs_url for env in fleet.published}

    for address in ("192.0.2.10", "192.0.2.11"):
        assert frames("MODIFIED", _own_service(address)) == {
            env_id: f"http://{address}/logs/{env_id}" for env_id in ("e-running", "e-stopped")
        }
        assert frames("MODIFIED", _own_service(address)) == {}
        assert fleet.handed == []
    assert frames("DELETED", _own_service("192.0.2.11")) == {"e-running": None, "e-stopped": None}


def test_an_address_that_moved_in_a_stream_gap_reaches_every_env_on_the_reconnect() -> None:
    core = FakeCoreV1()
    own = OwnAddress(_addressless(), OWN_SERVICE)
    changed: list[str] = []
    loop = WatchLoop(
        K8sClient("ns", core, None),
        LiveCache(),
        on_change=changed.append,
        known_env_ids=lambda: ["e1", "e2"],
        own_address=own,
    )
    core.services_named[OWN_SERVICE] = _own_service("192.0.2.10")

    loop._resync_and_replay("own-service")

    assert own.base_url == "http://192.0.2.10"
    assert set(changed) == {"e1", "e2"}


def test_cache_carries_the_deployment_stamp_through_resync_and_events() -> None:
    # Slice 083 (CT-05/D156): the stamp rides the cache the watch already fills — a listed pod lands
    # with it, every pod event re-extracts it (so a rolled pod's new id replaces the old), and an
    # unstamped (pre-slice) pod lands with no stamp.
    core = FakeCoreV1(pods=[_stamped(_pod("e1"), "2026-07-13 09:41:07Z")])
    cache = LiveCache()
    loop = WatchLoop(K8sClient("ns", core, None), cache)

    loop.resync()
    assert cache.get_pod("e1").deployment_id == "2026-07-13 09:41:07Z"

    rolled = {"type": "MODIFIED", "object": _stamped(_pod("e1"), "2026-07-14 08:00:00Z")}
    loop.on_event("pods", rolled)
    assert cache.get_pod("e1").deployment_id == "2026-07-14 08:00:00Z"

    loop.on_event("pods", {"type": "ADDED", "object": _pod("e2")})  # pre-slice pod: no annotation
    assert cache.get_pod("e2").deployment_id is None


def test_watch_thread_guard_fails_the_test_that_started_the_leak() -> None:
    # Slice 184 (R2): thread names are global, so the guard diffs thread identities across one
    # test. The leak fails the test that started it; once it is in the snapshot the next test's
    # diff is empty, so it is never charged to an innocent later one.
    release = threading.Event()
    before = live_watch_threads()
    leaked = threading.Thread(target=release.wait, name="watch-watchdog", daemon=True)
    leaked.start()
    try:
        with pytest.raises(AssertionError, match="watch-watchdog"):
            assert_no_watch_thread_leaked(before)
        assert_no_watch_thread_leaked(live_watch_threads())  # the next test's snapshot: clean
    finally:
        release.set()
        leaked.join(timeout=5.0)


def test_watch_thread_guard_ignores_the_suites_lookalike_threads() -> None:
    # Slice 184 (R2): only WatchLoop's own three thread names count. The suite starts threads
    # named `watch` of its own (test_pod_alive, test_departure) and the process carries pooled
    # workers that outlive any single test — a prefix match or a whole-process diff fails on those.
    release = threading.Event()
    before = live_watch_threads()
    decoys = [
        threading.Thread(target=release.wait, name=name, daemon=True)
        for name in ("watch", "AnyIO worker thread", "ThreadPoolExecutor-0_0")
    ]
    for decoy in decoys:
        decoy.start()
    try:
        assert live_watch_threads() == before
        assert_no_watch_thread_leaked(before)
    finally:
        release.set()
        for decoy in decoys:
            decoy.join(timeout=5.0)


def test_watch_thread_guard_passes_the_pre_armed_stop_site() -> None:
    # Slice 184 (R2): stop() before start() does NOT skip the threads — start() has no early
    # return on the flag — so the site spawns all three and joins none. The guard reads the flag as
    # start() runs, which is what tells it their exit condition was true before they ran: it joins
    # them instead of racing them, so the site passes every run and not by outrunning teardown.
    loop = WatchLoop(K8sClient("ns", FakeCoreV1(), None), LiveCache())

    with watch_thread_leak_guard():
        loop.stop()
        loop.start()

        assert [t.name for t in loop._threads] == ["watch-pods", "watch-services"]
        assert loop._watchdog.name == "watch-watchdog"

    assert not any(t.is_alive() for t in [*loop._threads, loop._watchdog])


# How long the leaked threads below stay alive on their own. A guard that judges — one
# `threading.enumerate()` read — sees them alive; a guard that waits them out misses them, which is
# how it misses the real leak (`watch.py`'s retry backoff, and the replay when it expires).
LEAKED_THREAD_LIFETIME = 0.3


@contextmanager
def _watch_loop_stopped_but_never_joined() -> Iterator[Callable[[], None]]:
    """Yields a callable that leaks a real ``WatchLoop`` the way the app lifespan does — ``start()``
    then ``stop()`` with no join (``app.py``). Both stream threads are parked inside ``stream``
    before the stop, so the leak is a fact and not a race; they wind down by themselves after
    ``LEAKED_THREAD_LIFETIME``, and are released and joined on the way out."""
    release = threading.Event()
    entered = threading.Semaphore(0)
    loops: list[WatchLoop] = []
    timer = threading.Timer(LEAKED_THREAD_LIFETIME, release.set)
    timer.start()

    class BlockingWatch:
        def stream(self, *_args: Any, **_kwargs: Any) -> Any:
            entered.release()
            release.wait()
            return
            yield  # pragma: no cover — make this a generator

        def stop(self) -> None:
            return

    def leak() -> None:
        loop = WatchLoop(
            K8sClient("ns", FakeCoreV1(), None), LiveCache(), watch_factory=BlockingWatch
        )
        loops.append(loop)
        loop.start()
        assert entered.acquire(timeout=5.0) and entered.acquire(timeout=5.0)
        loop.stop()  # sets the flag, joins nothing

    try:
        yield leak
    finally:
        timer.cancel()
        release.set()
        for loop in loops:
            for thread in [*loop._threads, loop._watchdog]:
                thread.join(timeout=5.0)
                assert not thread.is_alive()


def test_watch_thread_guard_fails_the_start_that_is_stopped_but_never_joined() -> None:
    # Slice 184 (R2): THE leak parked_watch exists to fix, and what the app lifespan itself does —
    # start() then stop() with no join (app.py). The threads outlive the stop and replay on_change
    # into whatever runs next, so the guard has no grace window they could expire inside: it judges
    # the instant the test ends, whatever the body cost.
    with _watch_loop_stopped_but_never_joined() as leak:
        with pytest.raises(AssertionError, match="watch-pods, watch-services"):
            with watch_thread_leak_guard():
                leak()


def test_watch_thread_guard_runs_for_a_test_that_never_asked_for_it(
    request: pytest.FixtureRequest,
) -> None:
    # Slice 184 (R2): the guard's whole product is one keyword over a two-line body — drop
    # `autouse`, or cut the body back to a bare yield, and the suite stays green and unguarded.
    # Both are pinned here: the fixture is in the fixture set of a test that requests nothing, and
    # driving that same fixture (`__wrapped__` is the undecorated generator) over a real leak fails
    # at its teardown.
    assert "no_watch_thread_outlives_the_test" in request.fixturenames

    guard = conftest.no_watch_thread_outlives_the_test.__wrapped__()
    next(guard)
    with _watch_loop_stopped_but_never_joined() as leak:
        leak()
        with pytest.raises(AssertionError, match="watch-pods, watch-services"):
            next(guard)
