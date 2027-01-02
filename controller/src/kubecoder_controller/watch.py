"""The k8s watch loop — the single source of live pod/env state (D002).

A daemon thread per watched resource (pods, services) runs ``list`` → ``watch`` → relist,
feeding normalised snapshots into the :class:`~kubecoder_controller.live.LiveCache`. An
initial synchronous resync warms both caches before ``/readyz`` flips ready; thereafter the
streams keep them current. A dropped/expired stream (410 Gone, network blip) is retried with
a fresh list of **its own kind**, so each cache self-heals without disturbing the other.

Where KubeCoder's links to itself go by the address of its own Service, a third thread watches that
one Service, by its name: the chart makes it, and it carries none of the labels the other two go by.
It feeds :class:`~kubecoder_controller.own_address.OwnAddress`.
"""

from __future__ import annotations

import logging
import os
import threading
import time
from collections.abc import Callable, Iterable
from typing import Any

from .constants import LABEL_ENV_ID, LABEL_FRONT_SERVICE, MANAGED_SELECTOR
from .k8s import K8sClient
from .live import LiveCache, LivePod, LiveService, live_pod_from_obj, live_service_from_obj
from .own_address import OwnAddress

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
# fresh watch.
CRASH_EXIT_CODE = 99
# How often the watchdog re-checks freshness.
WATCHDOG_TICK_SECONDS = 5.0

_ENV_KINDS = ("pods", "services")
# KubeCoder's own Service, a kind of its own beside the two that hold the envs' objects.
_OWN_SERVICE = "own-service"


def _default_watch_factory() -> Any:
    from kubernetes import watch as k8s_watch

    return k8s_watch.Watch()


def _labels_of(obj: Any) -> dict[str, str]:
    meta = obj.get("metadata") if isinstance(obj, dict) else getattr(obj, "metadata", None)
    return (meta.get("labels") if isinstance(meta, dict) else getattr(meta, "labels", None)) or {}


def env_id_of(obj: Any) -> str | None:
    return _labels_of(obj).get(LABEL_ENV_ID)


def is_front_service(obj: Any) -> bool:
    """True for an HTTPS-offload front Service — it carries the ``front-service`` marker label
    (slice 026, F1). The watch must NEVER key an env's main-Service cache slot from one of these
    (they share the env-id label but carry no LB IP), so it skips them in both resync and
    on_event."""
    return LABEL_FRONT_SERVICE in _labels_of(obj)


class WatchLoop:
    def __init__(
        self,
        client: K8sClient,
        cache: LiveCache,
        on_change: Callable[[str], None] | None = None,
        on_synced: Callable[[], None] | None = None,
        known_env_ids: Callable[[], Iterable[str]] | None = None,
        *,
        own_address: OwnAddress | None = None,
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
        # The durably-known env-ids (``MetadataStore.list_env_ids``), unioned with the caches to
        # form the reconnect replay set. Both composition roots wire it; a loop built without one
        # replays the caches alone.
        self._known_env_ids = known_env_ids
        # KubeCoder's own address, fed from the Service it names. One that names none is not
        # watched: the deployment sets ``externalBaseUrl``, or its chart names no Service.
        self._own_address = own_address
        watches_own = own_address is not None and own_address.service_name is not None
        self._kinds = (*_ENV_KINDS, _OWN_SERVICE) if watches_own else _ENV_KINDS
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
        """List every kind once and replace both caches wholesale — the initial warm-up, which
        must fill both before ``/readyz`` flips ready and before any thread starts. A
        *reconnect* relists one kind only (:meth:`_resync_kind`)."""
        for kind in self._kinds:
            self._resync_kind(kind)

    def _resync_kind(self, kind: str) -> None:
        """Relist ``kind`` and replace ONLY that kind's cache.

        The two streams reconnect independently and a wholesale replace is a *snapshot*
        overwrite, so a pods reconnect that also replaced the services cache would roll it back
        to the moment of that list — discarding whatever the services stream has already applied
        past it — and vice versa. Each stream owns its own cache."""
        if kind == _OWN_SERVICE:
            self._observe_own(self._client.get_service(self._own_address.service_name))
            return
        if kind == "pods":
            pods: dict[str, LivePod] = {}
            for pod in self._client.list_pods():
                env_id = env_id_of(pod)
                if env_id:
                    pods[env_id] = live_pod_from_obj(pod)
            self._cache.replace_pods(pods)
            return
        services: dict[str, LiveService] = {}
        for svc in self._client.list_services():
            # A front Service shares the env-id but is not the main Service — never let it
            # populate the env's main-Service slot (F1, else it wipes load_balancer_ip).
            if is_front_service(svc):
                continue
            env_id = env_id_of(svc)
            if env_id:
                services[env_id] = live_service_from_obj(svc)
        self._cache.replace_services(services)

    def _observe_own(self, service: Any | None) -> bool:
        """Hand KubeCoder's own Service on, ``None`` being one that isn't there. Returns whether its
        address changed."""
        return self._own_address.observe(live_service_from_obj(service).ipv4)

    def start(self) -> None:
        """Warm the cache synchronously, then start the per-resource watch threads."""
        self.resync()
        # Seed last-activity for EVERY kind *before* any thread starts, so a just-warmed
        # thread reads fresh and the watchdog has no warm-up false positive in the first
        # window (one resync warms them all; each per-kind clock must be set explicitly).
        self._mark_all_fresh()
        if self._on_synced is not None:
            self._on_synced()
        self._synced.set()
        self._threads = [
            threading.Thread(target=self._run, args=(kind,), name=f"watch-{kind}", daemon=True)
            for kind in self._kinds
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
            for kind in self._kinds:
                self._last_activity[kind] = now

    def _is_fresh(self, kind: str, now: float) -> bool:
        with self._activity_lock:
            last = self._last_activity.get(kind)
        return last is not None and (now - last) <= STALENESS_DEADLINE_SECONDS

    def _kind_for_thread(self, thread: threading.Thread) -> str:
        return thread.name.removeprefix("watch-")

    def is_alive(self) -> bool:
        """Ready iff the initial sync completed and every watch thread is both running *and*
        fresh — a thread blocked-but-alive inside a wedged ``stream`` reads unhealthy once its
        last activity is older than the staleness deadline (CT-02/CT-03)."""
        if not self._synced.is_set():
            return False
        now = self._clock()
        return all(
            t.is_alive() and self._is_fresh(self._kind_for_thread(t), now) for t in self._threads
        )

    # --- event handling ----------------------------------------------------------------

    def on_event(self, kind: str, event: dict[str, Any]) -> None:
        # Every received event keeps the thread fresh — including events we ignore, since the
        # signal we want is "the stream is delivering", not "a managed object changed".
        self._mark_fresh(kind)
        obj = event.get("object")
        deleted = event.get("type") == "DELETED"
        if kind == _OWN_SERVICE:
            # It holds no env, and every env's links to KubeCoder go by its address.
            if self._observe_own(None if deleted else obj):
                self._replay()
            return
        # A front Service (services stream) is a complete no-op on the watch path (F1): it shares
        # the env-id but is not the main Service, so it must never touch the env's main-Service
        # cache slot (set_service) NOR fire _on_change (a front Service has no bearing on env
        # status — a spurious reconcile/notification is wasted work). Early-return before BOTH.
        if kind == "services" and is_front_service(obj):
            return
        env_id = env_id_of(obj)
        if not env_id:
            return
        if kind == "pods":
            self._cache.set_pod(env_id, None if deleted else live_pod_from_obj(obj))
        else:
            self._cache.set_service(env_id, None if deleted else live_service_from_obj(obj))
        if self._on_change is not None:
            self._on_change(env_id)

    def _replay_env_ids(self) -> set[str]:
        """Every env the reconnect has to drive: the caches ∪ the durably-known records.

        The caches alone are not that set. A port-less env (no Service) whose pod vanished during
        the stream gap holds an entry in neither, so a cache-only replay would skip it entirely
        and leave it on whatever status it carried before the gap, never reaching ``stopped``."""
        known = set(self._known_env_ids()) if self._known_env_ids is not None else set()
        return self._cache.env_ids() | known

    def _replay(self) -> None:
        """Drive ``on_change`` over :meth:`_replay_env_ids`."""
        if self._on_change is not None:
            for env_id in self._replay_env_ids():
                self._on_change(env_id)

    def _resync_and_replay(self, kind: str) -> None:
        """Relist + replace this kind's cache, then :meth:`_replay` so a DELETE during the stream
        gap is reconciled away (the relist drops it) and a transition missed during the gap still
        emits. Re-seeds freshness for this kind alone on a successful reconnect (CT-05/CT-06) — the
        watchdog reads the clocks per kind, so marking them all would hide another stream's
        wedge."""
        self._resync_kind(kind)
        self._mark_fresh(kind)
        self._replay()

    def _run(self, kind: str) -> None:
        list_fn = (
            self._client.core_v1.list_namespaced_pod
            if kind == "pods"
            else self._client.core_v1.list_namespaced_service
        )
        selector = (
            {"field_selector": f"metadata.name={self._own_address.service_name}"}
            if kind == _OWN_SERVICE
            else {"label_selector": MANAGED_SELECTOR}
        )
        while not self._stop.is_set():
            watcher = self._watch_factory()
            try:
                for event in watcher.stream(
                    list_fn,
                    self._client.namespace,
                    **selector,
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
