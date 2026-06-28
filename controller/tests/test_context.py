"""Readiness probe truth (slice 007, CT-03) — the freshness signal flows through
``context.readiness()`` → ``/readyz``.

Driven through the standard ``make_context`` fixture with an injected fake clock (M-2), so
a stale watch is exercised without monkeypatching ``WatchLoop.is_alive``.
"""

from __future__ import annotations

import threading
from typing import Any

from kubecoder_controller.config import ControllerConfig, Settings
from kubecoder_controller.metadata import MetadataStore
from kubecoder_controller.watch import STALENESS_DEADLINE_SECONDS

from .conftest import FakeCoreV1, FakeRbacV1, make_context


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

    k8s = K8sClient(settings.namespace, FakeCoreV1(), FakeRbacV1())
    context = build_context(settings, config, k8s)
    shared = context.worker_status_cache
    assert context.store._worker_status_cache is shared
    assert context.notifications._worker_status_cache is shared
