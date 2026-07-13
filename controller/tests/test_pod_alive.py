"""The pod-alive marker (slice 082, CT-04..CT-09).

The marker means *"under the current op, the controller observed this env's pod alive"*. These
tests drive it the way production does — seed an env folder + the live cache, then enter the
**composed change hook** (`make_context`'s `on_change`, wired identically to `context.py`) — so the
stamp is proved reachable **without any bring-up running in this process**: that is what makes it
reach envs that were already running before the field existed.

All fake-only: no cluster, no network, no threads except the two the atomicity test races.
"""

from __future__ import annotations

import threading
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from kubecoder_controller.config import ControllerConfig, Settings
from kubecoder_controller.constants import LABEL_ENV_ID, LABEL_MANAGED_BY, MANAGED_BY
from kubecoder_controller.live import LiveCache, LivePod
from kubecoder_controller.metadata import EnvMetadata, EnvOp, MetadataStore, new_metadata
from kubecoder_controller.pod_alive import PodAliveObserver

from .conftest import make_context, write_env

REPO = "pvginkel/DesignAssistant"
ENV = "pvginkel-da-abc123"


class CountingStore(MetadataStore):
    """A store that counts record writes — the marker must be a *transition*, not an event: a
    steady-state running env costs zero metadata writes per hook entry (CT-09)."""

    def __init__(self, root: Path) -> None:
        super().__init__(root)
        self.writes = 0

    def write(self, meta: EnvMetadata) -> None:
        self.writes += 1
        super().write(meta)


def _observer(store: MetadataStore, cache: LiveCache) -> PodAliveObserver:
    return PodAliveObserver(store, cache)


def _hook(
    config: ControllerConfig,
    settings: Settings,
    metadata_store: MetadataStore,
    **kwargs: Any,
) -> tuple[Any, Any]:
    """The wired composition root: returns (context, on_change) — the hook the watch calls, with
    the observation composed ahead of the reconciler exactly as production wires it."""
    context = make_context(config, settings, metadata_store, **kwargs)
    return context, context.watch._on_change


# --- CT-04: an observed live pod stamps the marker, with no bring-up in this process ----


@pytest.mark.parametrize("op", [EnvOp.create, EnvOp.start])
@pytest.mark.parametrize(
    ("phase", "ready"),
    [("Running", True), ("Running", False), ("Pending", False), ("Pending", True)],
)
def test_observing_a_live_pod_stamps_the_marker(
    config: ControllerConfig,
    settings: Settings,
    metadata_store: MetadataStore,
    op: EnvOp,
    phase: str,
    ready: bool,
) -> None:
    # CT-04: seed the env folder + the cache and drive the composed hook — no create/start ran in
    # this process. Pending and Running, ready and not-ready, all count as alive.
    context, on_change = _hook(config, settings, metadata_store)
    write_env(metadata_store, ENV, REPO, op=op)
    context.cache.set_pod(ENV, LivePod(phase=phase, ready=ready))

    on_change(ENV)

    assert metadata_store.read(ENV).pod_alive_at is not None


@pytest.mark.parametrize("op", [EnvOp.stop, EnvOp.delete])
def test_a_live_pod_under_a_non_bringup_op_does_not_stamp(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore, op: EnvOp
) -> None:
    # The op gate: a still-present pod under a commanded stop/delete is not evidence of a bring-up
    # having come up — the marker only ever attaches to a create/start.
    context, on_change = _hook(config, settings, metadata_store)
    write_env(metadata_store, ENV, REPO, op=op)
    context.cache.set_pod(ENV, LivePod(phase="Running", ready=True))

    on_change(ENV)

    assert metadata_store.read(ENV).pod_alive_at is None


def test_an_absent_pod_never_stamps(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    _context, on_change = _hook(config, settings, metadata_store)
    write_env(metadata_store, ENV, REPO, op=EnvOp.start)  # cache empty — no pod at all

    on_change(ENV)

    assert metadata_store.read(ENV).pod_alive_at is None


# --- CT-05: a terminating pod does not stamp (the /stop → /start restart) ---------------


def test_the_terminating_old_pod_of_a_stop_start_restart_does_not_stamp(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # CT-05: /stop then /start with the OLD pod still Terminating in the cache. set_op(start) has
    # cleared the marker (start() proceeds on a `stopping` env); the dying pod must not re-stamp it,
    # or the departure detector would latch a false error on every routine restart.
    context, on_change = _hook(config, settings, metadata_store)
    write_env(metadata_store, ENV, REPO, op=EnvOp.create, manifest=None)
    context.cache.set_pod(ENV, LivePod(phase="Running", ready=True))
    on_change(ENV)  # the env is up: the marker is stamped
    assert metadata_store.read(ENV).pod_alive_at is not None

    # /stop: the op is recorded BEFORE the pod is touched → the marker is cleared…
    metadata_store.set_op(ENV, EnvOp.stop)
    # …and /start proceeds while the old pod is still Terminating.
    metadata_store.set_op(ENV, EnvOp.start)
    context.cache.set_pod(ENV, LivePod(phase="Running", ready=True, deleting=True))

    on_change(ENV)  # the terminating MODIFIED events of the dying pod
    on_change(ENV)

    assert metadata_store.read(ENV).pod_alive_at is None
    # …and the NEW pod, once it comes up, does stamp it.
    context.cache.set_pod(ENV, LivePod(phase="Pending", ready=False))
    on_change(ENV)
    assert metadata_store.read(ENV).pod_alive_at is not None


# --- CT-06: a failed pod does not stamp (the Retry against a corpse) --------------------


@pytest.mark.parametrize("phase", ["Failed"])
def test_a_failed_corpse_does_not_stamp_on_a_retrying_start(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore, phase: str
) -> None:
    # CT-06: an env with an evicted corpse still in the cache; the operator hits Retry →
    # set_op(start) clears the marker, and the corpse must not re-stamp it (or the failed-pod
    # recorder would re-fire during the operator's own Retry).
    context, on_change = _hook(config, settings, metadata_store)
    write_env(metadata_store, ENV, REPO, op=EnvOp.start)
    context.cache.set_pod(ENV, LivePod(phase=phase, ready=False, restart_reason="Evicted"))

    on_change(ENV)
    metadata_store.set_op(ENV, EnvOp.start)  # the Retry
    on_change(ENV)

    assert metadata_store.read(ENV).pod_alive_at is None


# --- CT-07: cleared by set_op only; the stamp's op check is atomic ----------------------


def test_set_op_clears_the_marker(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # CT-07: set_op is the marker's ONE clearer — every op, including a start (a re-drive must not
    # inherit the previous pod's evidence).
    context, on_change = _hook(config, settings, metadata_store)
    write_env(metadata_store, ENV, REPO, op=EnvOp.start)
    context.cache.set_pod(ENV, LivePod(phase="Running", ready=True))
    on_change(ENV)
    assert metadata_store.read(ENV).pod_alive_at is not None

    metadata_store.set_op(ENV, EnvOp.start)

    assert metadata_store.read(ENV).pod_alive_at is None


def test_other_mutators_leave_the_marker_alone(tmp_path: Path) -> None:
    # CT-07: nothing else clears it — set_error / clear_error / set_name all preserve it (only a new
    # op invalidates the evidence).
    from kubecoder_contracts import ErrorInfo

    store = MetadataStore(tmp_path)
    store.write(new_metadata(ENV, REPO))
    PodAliveObserver(store, _cache_with_live_pod()).observe(ENV)
    stamped = store.read(ENV).pod_alive_at
    assert stamped is not None

    store.set_error(ENV, ErrorInfo(type="internal", title="boom", time=datetime.now(UTC)))
    store.clear_error(ENV)
    store.set_name(ENV, "renamed")

    assert store.read(ENV).pod_alive_at == stamped


def _cache_with_live_pod() -> LiveCache:
    cache = LiveCache()
    cache.set_pod(ENV, LivePod(phase="Running", ready=True))
    return cache


class SlowReadStore(MetadataStore):
    """test_metadata.py's racing idiom, reused verbatim: a per-thread-name read pause that widens a
    read-modify-write window without ever waiting on the other thread."""

    def __init__(self, root: Path) -> None:
        super().__init__(root)
        self.read_delay: dict[str, float] = {}

    def read(self, env_id: str) -> EnvMetadata | None:
        meta = super().read(env_id)
        time.sleep(self.read_delay.get(threading.current_thread().name, 0.0))
        return meta


def _race(slow: Any, fast: Any) -> None:
    a = threading.Thread(target=slow, name="slow-mutator")
    b = threading.Thread(target=fast, name="fast-mutator")
    a.start()
    time.sleep(0.05)  # LEAD — let the slow one get inside its read-modify-write
    b.start()
    for t in (a, b):
        t.join(timeout=10)
        assert not t.is_alive(), f"{t.name} did not finish — the store deadlocked"


def test_a_stamp_racing_a_set_op_never_leaves_op_start_with_the_marker_present(
    tmp_path: Path,
) -> None:
    # CT-07: the real field in test_metadata.py's `locked`-seam race (which used a stand-in). With a
    # concurrent set_op(stop) forced to interleave, the record must never end up
    # {op: start, marker: present}: either the stamp lands first and the stop then clears it, or the
    # stamp sees the new op and declines. The op is never rolled back either way.
    store = SlowReadStore(tmp_path)
    store.write(new_metadata(ENV, REPO, EnvOp.start))
    store.read_delay["slow-mutator"] = 0.3
    observer = PodAliveObserver(store, _cache_with_live_pod())

    _race(lambda: observer.observe(ENV), lambda: store.set_op(ENV, EnvOp.stop))

    final = store.read(ENV)
    assert final.op is EnvOp.stop  # the stamp never rolls the commanded op back
    assert final.pod_alive_at is None  # and never leaves evidence under the new op


# --- CT-09: no repeat writes; an old record reads as marker-absent ----------------------


def test_a_steady_state_running_env_costs_no_repeat_writes(
    config: ControllerConfig, settings: Settings, tmp_path: Path
) -> None:
    # CT-09: writes are transitions, not events — the hook stamps once, then never writes again for
    # a steady-state running env, however many events arrive.
    store = CountingStore(tmp_path / "zfs")
    context, on_change = _hook(config, settings, store)
    write_env(store, ENV, REPO, op=EnvOp.start)
    context.cache.set_pod(ENV, LivePod(phase="Running", ready=True))

    on_change(ENV)
    writes_after_stamp = store.writes
    for _ in range(5):
        on_change(ENV)

    assert store.read(ENV).pod_alive_at is not None
    assert store.writes == writes_after_stamp  # not one further write


def test_the_hook_contains_a_failing_stamp(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # The hook runs on the watch thread: one env's stamp failure must never raise into it.
    class BoomStore(MetadataStore):
        def read(self, env_id: str) -> EnvMetadata | None:
            raise OSError("the share went away")

    cache = _cache_with_live_pod()
    PodAliveObserver(BoomStore(metadata_store.root), cache).observe(ENV)  # must not raise


def test_an_env_folder_that_raced_away_is_a_no_op(tmp_path: Path) -> None:
    # Edge: the record vanished under a delete between the cache observation and the stamp's re-read
    # → a no-op, and no folder is recreated on the share.
    store = MetadataStore(tmp_path)
    PodAliveObserver(store, _cache_with_live_pod()).observe(ENV)

    assert store.read(ENV) is None
    assert not store.metadata_path(ENV).exists()


# --- the wiring: a real pod event through the real WatchLoop reaches the marker ---------


def _cluster_pod(env_id: str, *, phase: str = "Running", deleting: bool = False) -> dict[str, Any]:
    obj: dict[str, Any] = {
        "metadata": {"labels": {LABEL_MANAGED_BY: MANAGED_BY, LABEL_ENV_ID: env_id}},
        "status": {"phase": phase, "conditions": [{"type": "Ready", "status": "True"}]},
        "spec": {"node_name": "srvk8s4"},
    }
    if deleting:
        obj["metadata"]["deletion_timestamp"] = "2026-07-01T12:00:00Z"
    return obj


def test_a_pod_event_through_the_wired_watch_stamps_the_marker(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # The composed hook is wired into the WatchLoop (both composition roots wire it identically):
    # a plain pod MODIFIED event — the cache update AND the observation — stamps the marker.
    context = make_context(config, settings, metadata_store)
    write_env(metadata_store, ENV, REPO, op=EnvOp.start)

    context.watch.on_event("pods", {"type": "MODIFIED", "object": _cluster_pod(ENV)})

    assert metadata_store.read(ENV).pod_alive_at is not None


def test_a_terminating_pod_event_through_the_wired_watch_does_not_stamp(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    context = make_context(config, settings, metadata_store)
    write_env(metadata_store, ENV, REPO, op=EnvOp.start)

    context.watch.on_event(
        "pods", {"type": "MODIFIED", "object": _cluster_pod(ENV, deleting=True)}
    )

    assert metadata_store.read(ENV).pod_alive_at is None
