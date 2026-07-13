"""The pod-alive marker — *"under the current op, the controller observed this env's pod alive"*
(slice 082).

Pod state lives only in the in-memory :class:`~kubecoder_controller.live.LiveCache`, so a controller
restart erases it — and an env whose pod was evicted then looks exactly like a bring-up that never
had a pod. This module records the missing fact **durably**, on the env's ``metadata.json``
(``podAliveAt``), from the same observations the cache is fed by.

**What it records.** Evidence of *observation*, not of creation: the stamp fires on seeing an
**alive** pod (:func:`~kubecoder_controller.live.pod_liveness`) under a bring-up op — no bring-up
need have run in this process. That is what reaches envs that were already running before the field
existed (a controller deploy does not restart env pods), and it is why the recovery pass — which
runs its startup kick *after* the watch warms the cache — is the backfill for every running env.

**The two exclusions are load-bearing.** A **terminating** pod never stamps: after ``/stop`` →
``/start`` (the routine restart — ``start()`` proceeds on a ``stopping`` env), ``set_op(start)`` has
cleared the marker while the *old* pod is still Terminating; if the dying pod could re-stamp it, an
uncommanded-departure detector would latch a false error on every restart. A **failed** pod never
stamps: on a Retry against an evicted corpse, ``set_op(start)`` clears the marker while the corpse
is still present; if the corpse could stamp it, the failed-pod recorder would re-fire during the
operator's own Retry. Both are decided by the one predicate in ``live.py``.

**The stamp is atomic against a racing op change.** It runs inside the store's per-env
serialisation (``MetadataStore.locked``): re-read the record, check the op is *still* a bring-up op
and the marker is *still* absent, write. So a concurrent ``set_op`` can neither be rolled back by
the stamp nor slip between its check and its write.

**Writes are transitions, not events**: an already-stamped env costs zero metadata writes, so a
steady-state running env pays only the record read the hook already implies.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime

from .live import LiveCache, PodLiveness, pod_liveness
from .metadata import BRINGUP_OPS, MetadataStore

logger = logging.getLogger(__name__)


class PodAliveObserver:
    """Maintains the durable pod-alive marker from live-cache observations.

    Wired into the composed watch change hook (ahead of the reconciler, in both composition roots)
    and into the recovery pass, which backfills every already-running env at controller start."""

    def __init__(self, metadata_store: MetadataStore, cache: LiveCache) -> None:
        self._meta = metadata_store
        self._cache = cache

    def observe(self, env_id: str) -> None:
        """Record that ``env_id``'s pod is alive, if the cache says it is and the record is an
        unstamped bring-up. A no-op otherwise.

        Never raises: it runs on the watch thread (and on the recovery pass), where one env's
        failure must not take the caller down — contained exactly as the recovery pass contains
        its per-env failures."""
        if pod_liveness(self._cache.get_pod(env_id)) is not PodLiveness.alive:
            return
        try:
            self._stamp(env_id)
        except Exception:  # noqa: BLE001 — one env's stamp must never break the watch hook
            logger.exception("pod-alive stamp failed for env %s", env_id)

    def _stamp(self, env_id: str) -> None:
        # The check and the write are ONE unit against the record: the op is re-read *inside* the
        # store's per-env lock, so a ``set_op`` racing this stamp either lands first (and this
        # stamp then sees the new op and declines) or waits (and then clears the marker this stamp
        # just wrote). It can never end up as {op: <new>, marker: present}.
        with self._meta.locked(env_id):
            meta = self._meta.read(env_id)
            if meta is None:
                return  # the env folder raced away under a delete — a no-op, not a crash
            if meta.op not in BRINGUP_OPS or meta.pod_alive_at is not None:
                return  # not a bring-up op, or already stamped (a transition, not an event)
            self._meta.write(meta.model_copy(update={"pod_alive_at": datetime.now(UTC)}))
        logger.info("env %s: pod observed alive (pod-alive marker set)", env_id)
