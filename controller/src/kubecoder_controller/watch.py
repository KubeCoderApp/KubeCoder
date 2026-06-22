"""The k8s watch loop — the single source of live pod/env state (D002).

A daemon thread per watched resource (pods, services) runs ``list`` → ``watch`` → relist,
feeding normalised snapshots into the :class:`~kubecoder_controller.live.LiveCache`. An
initial synchronous resync warms the cache before ``/readyz`` flips ready; thereafter the
streams keep it current. A dropped/expired stream (410 Gone, network blip) is retried with
a fresh list, so the cache self-heals.
"""

from __future__ import annotations

import logging
import os
import threading
import time
from collections.abc import Callable
from typing import Any

from .constants import LABEL_ENV_ID, LABEL_FRONT_SERVICE, MANAGED_SELECTOR
from .k8s import K8sClient
from .live import LiveCache, LivePod, LiveService, live_pod_from_obj, live_service_from_obj

logger = logging.getLogger(__name__)

WATCH_TIMEOUT_SECONDS = 300
RETRY_BACKOFF_SECONDS = 2.0
# Client-side read timeout on the stream, strictly greater than the server-side watch
# timeout so a *genuinely hung* apiserver read raises (and the loop reconnects) instead of
# blocking the thread forever (CT-01).
WATCH_REQUEST_TIMEOUT_SECONDS = WATCH_TIMEOUT_SECONDS + 30
# A watch thread is stale (and the pod should be recreated by the kubelet) once it has gone
# this long without an event/resync — well past one server timeout window (CT-02/CT-04).
STALENESS_DEADLINE_SECONDS = 2 * WATCH_TIMEOUT_SECONDS
# Non-zero exit code the crash-only watchdog uses so the kubelet restarts the pod with a
# fresh watch (matches the DockerImages reference; D-B).
CRASH_EXIT_CODE = 99
# How often the watchdog re-checks freshness.
WATCHDOG_TICK_SECONDS = 5.0

_WATCH_KINDS = ("pods", "services")


def _default_watch_factory() -> Any:
    from kubernetes import watch as k8s_watch

    return k8s_watch.Watch()


def _labels_of(obj: Any) -> dict[str, str]:
    meta = obj.get("metadata") if isinstance(obj, dict) else getattr(obj, "metadata", None)
    return (
        (meta.get("labels") if isinstance(meta, dict) else getattr(meta, "labels", None)) or {}
    )


def env_id_of(obj: Any) -> str | None:
    return _labels_of(obj).get(LABEL_ENV_ID)


def is_front_service(obj: Any) -> bool:
    """True for an HTTPS-offload front Service — it carries the ``front-service`` marker label
    (slice 026, F1). The watch must NEVER key an env's main-Service cache slot from one of these
    (they share the env-id label but carry no LB IP / DNS), so it skips them in both resync and
    on_event."""
    return LABEL_FRONT_SERVICE in _labels_of(obj)


class WatchLoop:
    def __init__(
        self,
        client: K8sClient,
        cache: LiveCache,
        on_change: Callable[[str], None] | None = None,
        on_synced: Callable[[], None] | None = None,
        *,
        watch_factory: Callable[[], Any] = _default_watch_factory,
        clock: Callable[[], float] = time.monotonic,
        exit_fn: Callable[[int], None] = os._exit,
    ) -> None:
        self._client = client
        self._cache = cache
        # Called with an env-id after each cache update so the event reconciler can emit on a
        # status transition (3c); and once after the initial resync to baseline statuses
        # *without* emitting (so a controller restart doesn't re-announce running envs).
        self._on_change = on_change
        self._on_synced = on_synced
        # Test seam (slice 007): injectable Watch factory / clock / process-exit, defaulted to
        # production values so the call sites stay unchanged.
        self._watch_factory = watch_factory
        self._clock = clock
        self._exit_fn = exit_fn
        self._synced = threading.Event()
        self._stop = threading.Event()
        self._threads: list[threading.Thread] = []
        self._watchdog: threading.Thread | None = None
        # Per-kind last-activity timestamp (monotonic), updated on every received event + each
        # resync; drives the freshness signal feeding /readyz and the crash-only watchdog.
        self._last_activity: dict[str, float] = {}
        self._activity_lock = threading.Lock()

    # --- lifecycle ---------------------------------------------------------------------

    def resync(self) -> None:
        """List pods + services once and replace the cache wholesale (initial warm-up and
        post-drop reconciliation)."""
        pods: dict[str, LivePod] = {}
        for pod in self._client.list_pods():
            env_id = env_id_of(pod)
            if env_id:
                pods[env_id] = live_pod_from_obj(pod)
        services: dict[str, LiveService] = {}
        for svc in self._client.list_services():
            # A front Service shares the env-id but is not the main Service — never let it
            # populate the env's main-Service slot (F1, else it wipes dns_name/load_balancer_ip).
            if is_front_service(svc):
                continue
            env_id = env_id_of(svc)
            if env_id:
                services[env_id] = live_service_from_obj(svc)
        self._cache.replace_pods(pods)
        self._cache.replace_services(services)

    def start(self) -> None:
        """Warm the cache synchronously, then start the per-resource watch threads."""
        self.resync()
        # Seed last-activity for BOTH kinds *before* any thread starts, so a just-warmed
        # thread reads fresh and the watchdog has no warm-up false positive in the first
        # window (one resync warms both caches; both per-kind clocks must be set explicitly).
        self._mark_all_fresh()
        if self._on_synced is not None:
            self._on_synced()
        self._synced.set()
        self._threads = [
            threading.Thread(target=self._run, args=("pods",), name="watch-pods", daemon=True),
            threading.Thread(
                target=self._run, args=("services",), name="watch-services", daemon=True
            ),
        ]
        for thread in self._threads:
            thread.start()
        self._watchdog = threading.Thread(
            target=self._watchdog_loop, name="watch-watchdog", daemon=True
        )
        self._watchdog.start()

    def stop(self) -> None:
        self._stop.set()

    # --- readiness ---------------------------------------------------------------------

    @property
    def synced(self) -> bool:
        return self._synced.is_set()

    def _mark_fresh(self, kind: str) -> None:
        with self._activity_lock:
            self._last_activity[kind] = self._clock()

    def _mark_all_fresh(self) -> None:
        now = self._clock()
        with self._activity_lock:
            for kind in _WATCH_KINDS:
                self._last_activity[kind] = now

    def _is_fresh(self, kind: str, now: float) -> bool:
        with self._activity_lock:
            last = self._last_activity.get(kind)
        return last is not None and (now - last) <= STALENESS_DEADLINE_SECONDS

    def _kind_for_thread(self, thread: threading.Thread) -> str:
        return "pods" if thread.name == "watch-pods" else "services"

    def is_alive(self) -> bool:
        """Ready iff the initial sync completed and every watch thread is both running *and*
        fresh — a thread blocked-but-alive inside a wedged ``stream`` reads unhealthy once its
        last activity is older than the staleness deadline (CT-02/CT-03)."""
        if not self._synced.is_set():
            return False
        now = self._clock()
        return all(
            t.is_alive() and self._is_fresh(self._kind_for_thread(t), now)
            for t in self._threads
        )

    # --- event handling ----------------------------------------------------------------

    def on_event(self, kind: str, event: dict[str, Any]) -> None:
        # Every received event keeps the thread fresh — including events we ignore, since the
        # signal we want is "the stream is delivering", not "a managed object changed".
        self._mark_fresh(kind)
        obj = event.get("object")
        # A front Service (services stream) is a complete no-op on the watch path (F1): it shares
        # the env-id but is not the main Service, so it must never touch the env's main-Service
        # cache slot (set_service) NOR fire _on_change (a front Service has no bearing on env
        # status — a spurious reconcile/notification is wasted work). Early-return before BOTH.
        if kind == "services" and is_front_service(obj):
            return
        env_id = env_id_of(obj)
        if not env_id:
            return
        deleted = event.get("type") == "DELETED"
        if kind == "pods":
            self._cache.set_pod(env_id, None if deleted else live_pod_from_obj(obj))
        else:
            self._cache.set_service(env_id, None if deleted else live_service_from_obj(obj))
        if self._on_change is not None:
            self._on_change(env_id)

    def _resync_and_replay(self, kind: str) -> None:
        """Relist + replace the cache wholesale, then replay ``on_change`` for every cached
        env-id so a DELETE during the stream gap is reconciled away (the relist drops it) and a
        transition missed during the gap still emits. Re-seeds freshness for the kind on a
        successful reconnect (CT-05/CT-06)."""
        self.resync()
        self._mark_fresh(kind)
        if self._on_change is not None:
            for env_id in self._cache.env_ids():
                self._on_change(env_id)

    def _run(self, kind: str) -> None:
        list_fn = (
            self._client.core_v1.list_namespaced_pod
            if kind == "pods"
            else self._client.core_v1.list_namespaced_service
        )
        while not self._stop.is_set():
            watcher = self._watch_factory()
            try:
                for event in watcher.stream(
                    list_fn,
                    self._client.namespace,
                    label_selector=MANAGED_SELECTOR,
                    timeout_seconds=WATCH_TIMEOUT_SECONDS,
                    _request_timeout=WATCH_REQUEST_TIMEOUT_SECONDS,
                ):
                    if self._stop.is_set():
                        break
                    self.on_event(kind, event)
                # Clean stream end (server-timeout reconnect): resync + replay too, so a DELETE
                # or transition during the gap is reconciled (not only on the except path).
                if not self._stop.is_set():
                    self._resync_and_replay(kind)
            except Exception:  # noqa: BLE001 — relist + retry; the watchdog is the real backstop
                logger.exception("%s watch stream error; resyncing", kind)
                time.sleep(RETRY_BACKOFF_SECONDS)
                try:
                    self._resync_and_replay(kind)
                except Exception:  # noqa: BLE001
                    logger.exception("%s resync after watch error failed", kind)
            finally:
                watcher.stop()

    # --- crash-only watchdog -----------------------------------------------------------

    def _unhealthy_kind(self) -> str | None:
        """The first watch kind that is dead (thread not alive) or stale (no activity within
        the deadline), or ``None`` if all kinds are healthy."""
        now = self._clock()
        for thread in self._threads:
            kind = self._kind_for_thread(thread)
            if not thread.is_alive():
                return kind
            if not self._is_fresh(kind, now):
                return kind
        return None

    def _check_watchdog(self) -> None:
        """Evaluate the dead/stale condition once and, if tripped, exit non-zero so the
        kubelet restarts the pod with a fresh watch. Never fires during shutdown (CT-04)."""
        if self._stop.is_set():
            return
        kind = self._unhealthy_kind()
        if kind is None:
            return
        with self._activity_lock:
            last = self._last_activity.get(kind)
        age = (self._clock() - last) if last is not None else None
        if age is not None:
            logger.warning(
                "%s watch stale: last activity %.0fs ago (deadline %ds)",
                kind,
                age,
                STALENESS_DEADLINE_SECONDS,
            )
        logger.error("watch %s dead/stale; exiting for kubelet restart", kind)
        self._exit_fn(CRASH_EXIT_CODE)

    def _watchdog_loop(self) -> None:
        while not self._stop.wait(WATCHDOG_TICK_SECONDS):
            self._check_watchdog()
