"""The controller's single change chokepoint.

:class:`ChangeReconciler` is the one place that answers "did this environment change?". The watch
and the lifecycle service both call :meth:`reconcile` after they change an env; it re-derives the
env's projection and hands it to both surface-① state streams — the per-env
:class:`~kubecoder_controller.env_state_stream.EnvStateHub` and the fleet-wide
:class:`~kubecoder_controller.fleet_stream.FleetStreamHub` — each of which runs its own
whole-``Environment`` change gate over what it is handed, so neither observes the cluster itself.
On startup :meth:`baseline` walks every env, which is what seeds those gates.

The fleet stream carries a second env-keyed channel this class feeds the same way — the env's
Claude Code session set (slice 189). It is derived beside the projection and published beside it,
under the same lock, so the one answer to "did this env change?" answers for both; it stays OFF the
projection because it moves on every Claude turn, and a turn must not re-render an env's card.

What the controller pushes is state: no display word, no typed event, no judgement about whether a
human should be told. That decision belongs to the client, which derives it from the state it
holds.

One field is not compared by value alone: an env in use projects ``last_env_activity`` as the
instant of assembly (slice 243), so two projections of an unchanged in-use env always differ in it.
This class holds back a projection whose only change is that instant, so a state frame moves when an
env goes in or out of use or its recorded value moves, and never because time passed.
"""

from __future__ import annotations

import logging
import threading

from .env_state_stream import EnvStateHub
from .fleet_stream import FleetStreamHub
from .store import EnvironmentStore, Projection

logger = logging.getLogger(__name__)


class ChangeReconciler:
    """Turns a change to an env into the projection its subscribers see — and, being the single
    change chokepoint, the single feed of both surface ① state streams. Every projection it derives
    is handed to both hubs — save one that differs from the last one it handed over only in an
    in-use env's instant — and every env it confirms gone is forgotten by both."""

    def __init__(
        self,
        store: EnvironmentStore,
        state_hub: EnvStateHub,
        fleet_hub: FleetStreamHub,
    ) -> None:
        self._store = store
        self._state_hub = state_hub
        self._fleet_hub = fleet_hub
        self._lock = threading.Lock()
        # The projection last handed to both hubs, per env — what an in-use env's next projection
        # is compared against with its instant set aside. Written under ``_lock`` only.
        self._handed: dict[str, Projection] = {}

    def baseline(self) -> None:
        """Publish every env's current projection (post-restart, post-resync).

        This is the pass that hands a per-env subscriber attached before the watch's first sync its
        connect snapshot, and that seeds the fleet stream's change gate — so the first post-startup
        reconcile of an env that has not moved pushes nothing to a client attached since."""
        with self._lock:
            for projection in self._store.projections():
                env_id = projection.environment.env_id
                if self._moved(env_id, projection):
                    self._hand_over(env_id, projection)
                self._fleet_hub.publish_sessions(env_id, self._store.sessions(env_id))

    def reconcile(self, env_id: str) -> None:
        """Derive and publish as ONE unit under ``_lock``.

        The derive is *inside* the lock deliberately. With it outside, two threads reconciling the
        same env interleave in exactly the wrong order: the one holding the OLDER snapshot publishes
        after the newer one, so both hubs' change gates come to rest on the stale projection and
        the controller then stays quiet on a card it has just made wrong. Neither hub's ``publish``
        blocks, so holding the lock across them costs nothing. The unit is atomic against the other
        holders of ``_lock``, not against the watch thread — it writes the live cache without this
        lock, so the projection can still straddle a cache update. That skew is bounded and
        self-correcting: the pod update that caused it fires its own ``on_change``, and the next
        reconcile publishes the corrected projection.

        **The vanish arm confirms before it announces.** ``EnvironmentStore.get`` answers ``None``
        for a record that is absent and for one whose read faulted — one answer, deliberately
        (``MetadataStore._read_bytes``) — and this is the one consumer that turns it into something
        a user sees. A record still on the share is a read fault, not a departure: neither hub
        forgets it and nothing is published, so the env keeps both gates and its subscribers keep
        it. A record genuinely gone still rides THIS reconcile to both hubs — the confirmation adds
        no delay, no absence counter and no retry.

        **Lock ordering — the invariant this rests on.** ``_lock`` sits ABOVE whatever
        :meth:`EnvironmentStore.get` takes: the live cache's lock, and — on the poison-record repair
        branch — the per-env ``MetadataStore`` lock. So this method holds ``_lock`` across a store
        *write*; that repair is the one exempt write, and ``metadata.py`` keeps its reads lock-free
        precisely to keep the edge that narrow. What makes it acyclic is that the edge runs ONE WAY:
        **no caller may hold a metadata env lock across a call into this class that takes
        ``_lock``** — :meth:`reconcile`, :meth:`baseline` and :meth:`forget` alike, since the cycle
        closes through any of them (each can wait on ``_lock`` while its holder waits on that env's
        metadata lock inside a repair). The three holders of ``MetadataStore.locked`` outside the
        store — ``PodAliveObserver.observe``, ``DepartureDetector.check`` and
        ``UpgradeRollService._record_failure`` — each leave their ``with`` block before reconciling.
        The one call a lock holder does make into this class is the quarantine's
        :meth:`publish_repaired`, which takes no lock here."""
        with self._lock:
            projection = self._store.project(env_id)
            if projection is None:
                if self._store.has_record(env_id):
                    logger.error(
                        "env %s: the record is still on the share but did not project; keeping the "
                        "env on both streams rather than announcing a departure",
                        env_id,
                    )
                    return
                self._handed.pop(env_id, None)
                self._state_hub.forget(env_id)
                self._fleet_hub.forget(env_id)
                return
            if self._moved(env_id, projection):
                self._hand_over(env_id, projection)
            self._fleet_hub.publish_sessions(env_id, self._store.sessions(env_id))

    def _moved(self, env_id: str, projection: Projection) -> bool:
        """Whether ``projection`` is a change from the one last handed over for ``env_id``, as far
        as this class can tell before the hubs compare it whole.

        Only an env in use at both projections is compared here, with ``last_env_activity`` set
        aside: there it is the instant of assembly, which moves on every read. Everything else is
        left to the hubs' own whole-projection gate."""
        handed = self._handed.get(env_id)
        if handed is None or not (handed.in_use and projection.in_use):
            return True
        last = handed.environment.last_env_activity
        return projection.environment.model_copy(update={"last_env_activity": last}) != (
            handed.environment
        )

    def _hand_over(self, env_id: str, projection: Projection) -> None:
        self._handed[env_id] = projection
        self._state_hub.publish(env_id, projection.environment)
        self._fleet_hub.publish(env_id, projection.environment)

    def forget(self, env_id: str) -> None:
        """The delete path's own vanish: the env folder is gone, so nothing can re-derive it.

        Serialized against :meth:`reconcile` under ``_lock``, so a concurrent reconcile holding a
        pre-delete projection cannot publish it back behind the departure."""
        with self._lock:
            self._handed.pop(env_id, None)
            self._state_hub.forget(env_id)
            self._fleet_hub.forget(env_id)

    def publish_repaired(self, env_id: str) -> None:
        """Publish ``env_id``'s projection from outside the transition machinery.

        The one caller is the metadata store's poison-record repair (``MetadataStore._quarantine``),
        wired in at the composition roots — a narrow, declared exception to the rule that this class
        is the only thing deciding when a projection goes out. The repair has to push for itself:
        the reads that most often meet a corrupt record are the lifecycle services' own, which
        reconcile nothing afterwards, so the repaired env would sit stale on both streams until
        something unrelated moved it.

        Holds NO lock, and here that is load-bearing rather than merely unnecessary: the repair can
        fire from a read this reconciler itself takes while holding ``_lock``
        (:meth:`reconcile` → ``EnvironmentStore.get`` → ``MetadataStore.read``), and ``_lock`` is a
        plain non-reentrant ``threading.Lock``."""
        env = self._store.get(env_id)
        if env is None:
            return  # torn down between the repair and this projection
        self._state_hub.publish(env_id, env)
        self._fleet_hub.publish(env_id, env)

    def job_settled(self, env_id: str) -> None:
        """The env's last outstanding lifecycle job has finished — wake its state subscribers.

        Carries no projection and moves neither hub's change gate, so it holds no lock: it is a
        wake, not an answer to "did this env change?". The one caller is the lifecycle gate
        (``EnvGate``'s ``on_settled``), and the one consumer is an ① wait (``env_wait.py``), whose
        predicate is anchored on the bring-up its own call scheduled. Without it a bring-up whose
        final projection published *while it still held the job slot* — a kept pod that was already
        Ready, so nothing changed after — would leave that wait unanswered until its budget
        expired."""
        self._state_hub.poke(env_id)

    def publish_agent_notification(self, env_id: str, message: str) -> None:
        """Forward a worker ``notification`` onto the fleet stream's notification channel.

        A notification is not a state change, so this holds no lock and moves neither stream's state
        channel. It is the one fact no later fetch recovers, which is why that channel is identified
        and replayable where the state frames are neither. The frame carries the env-id and the
        message only: a client of that stream holds the env, so the display name is one it already
        has."""
        self._fleet_hub.publish_notification(env_id, message)
