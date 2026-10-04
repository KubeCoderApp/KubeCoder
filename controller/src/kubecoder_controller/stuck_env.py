"""The stuck-env pass — the periodic backstop for an env left with **no pod**, long past
the ``create``/``start`` it is under (slice 023, #60; slice 082).

A bring-up runs fire-and-forget on a worker thread (``EnvironmentService._bring_up``): it
applies the ConfigMap/Secret/Service then creates the pod. If the process dies between
the object-apply and the pod-create, the env is left with objects applied, **no pod**, and —
because the failure was a process death, not an exception — **no recorded error**. Status is
a pure function of the op + live pod (status.py), so such an env re-derives
``provisioning``/``starting`` forever and nothing ever rescues it.

:class:`StuckEnvService` detects that shape and **records an error** (``append_issue``) so the
env derives ``error`` and is retained for the operator to Retry — which re-runs the existing
``_bring_up``, safe to repeat because of the D7/D8 idempotency fixes. :class:`StuckEnvLoop` is the
periodic daemon that runs the pass (plus a one-shot startup kick wired in the app lifespan),
mirroring the slice-007 watch watchdog's daemon-thread + injected-clock + ``_stop`` Event shape.

**It is also the backstop for a departure that left no error on the record** (``departure.py``,
D154) — two shapes, both structural rather than unlucky: a pod that vanished **while the controller
was down** (after a restart the relist simply never sees it, so no ``DELETED`` is ever delivered),
and a pod the Eviction API took, which the live detector classifies as **planned** and deliberately
records nothing for (slice 217). Either lands here as *"no pod, past the grace window"* — the same
shape as an interrupted bring-up. A **port-less env** (no Service) is *not* a third such shape: the
reconnect replay drives the caches **∪** the durably-known records
(``watch.py:_replay_env_ids``, slice 063), so an env absent from ``LiveCache.env_ids()`` once its
pod is gone is revisited there too.

So the pass reads the **pod-alive marker** (``metadata.py``, ``stuck-env.md``) to know **which
incident it is looking at**, and does what is true of it.

Marker **present** ⇒ the controller observed this env's pod alive under this very op, it is gone
now, and nothing recorded an error for it. A scheduled node drain is exactly that shape — it either
takes the controller down along with the env pods, or is read as planned and recorded nowhere — so
the pass **starts the environment again** instead of recording anything (slice 163, #633): those
envs were running, and they come back with no operator action. **Exactly one attempt**, and nothing
holds a count: ``start()`` records a new op and ``set_op`` is the marker's one clearer, so the
attempt erases the evidence that selected the env, and a bring-up that then fails reaches the next
pass marker-**absent**.

Marker **absent** ⇒ nothing ever observed a pod under this op, and the pass **cannot tell** an
interrupted bring-up from a pod that departed before this controller ever saw it — nor either of
those from a bring-up that is merely still **queued** on the executor, nor from an attempt this pass
issued and lost to another process death — so it asserts no cause at all (:func:`_no_pod_error`).

**The pass stands down for good once this process has been signalled** (``shutdown.py``, slice 217).
An outgoing controller must drive nothing: its bring-back's ``start`` records a new op, whose
``set_op`` clears the pod-alive marker of an env the drain is killing, and that start is accepted
(``CapacityGate`` reads the per-node env count, never cordon state) and then killed mid-bring-up by
``executor.shutdown`` — leaving the replacement controller a fresh grace window and a
:func:`_no_pod_error` on an env it would otherwise have brought straight back. The **whole** pass
stands down, not just the bring-back: the two backfills, the interrupted-delete resume and the
orphan sweep all wait for the replacement controller's one-shot boot pass, which runs before its
socket opens (``app.py``).
"""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable
from datetime import UTC, datetime
from typing import TYPE_CHECKING

from kubecoder_contracts import EnvIssue, IssueSeverity

from . import layout
from .change_reconciler import ChangeReconciler
from .env_gate import JobKind
from .errors import cause_text
from .live import LiveCache
from .metadata import BRINGUP_OPS, EnvMetadata, EnvOp, MetadataStore
from .pod_alive import PodAliveObserver
from .ready_watermark import ReadyWatermarkObserver
from .shutdown import ShutdownMark
from .storage import StorageManager

if TYPE_CHECKING:
    from .environment_service import EnvironmentService

logger = logging.getLogger(__name__)

# How long an env may sit in ``create``/``start`` with no pod and no error before the pass treats it
# as a stuck (interrupted) bring-up — set well past the ordinary bring-up, so the pass is a backstop
# and not a race with the happy path (D4). It is a **heuristic, not a guarantee**: a bring-up a pool
# thread has picked up holds the job slot and is skipped however slow it is, but one still QUEUED
# behind the four bring-up workers (a cold clone runs for minutes) holds no slot and can sail past
# this window — such an env IS judged stuck, deliberately and self-limitingly (see
# :func:`_no_pod_error`, and ``_bring_up``'s clear of the stored issue list at the top of its own
# execution, which erases whatever was recorded in that queued window). Measured from
# ``op_set_at`` (D1).
GRACE = 300.0
# How often the periodic loop runs the pass (D4). Module-level constants in the style of
# ``POD_DELETE_WAIT_SECONDS`` — deliberately not controller-config fields.
TICK = 60.0


def _no_pod_error(time: datetime) -> EnvIssue:
    """The text for a pod-less env carrying **no** pod-alive marker — the branch that must be honest
    about what it cannot know (slice 082).

    **Four** histories produce *"no pod, and no pod was ever observed alive under this op"*, and
    **the pass cannot tell them apart**:

    1. the bring-up genuinely never got a pod — a process death between the object-apply and the
       pod-create (slice 023; and every deploy restarts the controller);
    2. the pod departed (or was already terminating/failed) **before this controller ever observed
       it alive**, so nothing could stamp the marker — the one-off first-start window the invariant
       deliberately costs (``stuck-env.md``, "the one thing the invariant costs");
    3. the bring-up simply **has not run yet** — submitted, but still queued behind the four
       bring-up workers past the grace window (the third bullet below; CT-26b pins it). Nothing was
       interrupted and no pod ever went away: there is not yet anything to see;
    4. the pass itself **already started this env once** — the marker-present branch
       (:meth:`StuckEnvService._bring_back`) issued a start, whose ``set_op`` cleared the marker,
       and that bring-up was then lost. Nothing records the attempt (slice 163 keeps no counter and
       no attempted-at field), so from here it is indistinguishable from 1.

    So the text asserts **no cause as fact** — not *"the controller restarted"*, not *"the pod was
    never created"*: the old wording claimed both, and told an env that had been running for weeks
    before it was evicted that its pod had never existed. It names the histories it cannot rule out
    as *possibilities*, and does not claim they are exhaustive of anything.

    Which is also why it is **not** weakened to mention an attempt now that history 4 exists: for
    that env the pass genuinely cannot know one was made, and saying so would be the same kind of
    unestablished claim. Only :func:`_bring_back_failed_error` — written on the one path that
    issues the start and records the failure in the same call stack — may say KubeCoder tried.

    What it states instead is exactly what **this pass establishes**: the env has **no pod** (the
    live cache shows none) and the ``create``/``start`` it is under was set **more than the grace
    window ago** (``op_set_at``) — plus those possibilities, and the action. Two further claims are
    deliberately **absent**, because the pass cannot make them either:

    * *the environment's objects are in place* — it reads ``metadata.json`` and the live **pod**
      cache, and nothing else: it never looks at the ConfigMap / Secret / Service. The very
      failure it is describing is a process death *during* the object-apply → pod-create span, which
      can land **between** two object applies and leave the objects partial.
    * *no bring-up is running for it* — all it has is ``job_in_flight(env_id) != JobKind.bringup``,
      and the job slot is acquired on the **worker** thread (``env_gate.job``): between
      ``executor.submit`` and a pool thread picking the work up — four bring-up workers, and a cold
      clone runs for minutes — ``job_in_flight`` reports **nothing in flight, for an unbounded
      time**, while ``op_set_at`` was stamped at *submit*. So a bring-up queued past the grace
      window reaches this branch, and must not be told, as fact, that nothing is running for it.
      The error is still recorded — that shape is self-limiting (the grace makes it rare, and the
      bring-up clears the stored issue list at the top of its own execution, so this entry does not
      outlive the attempt it was wrong about) — but the *sentence* says no such thing.

    It is what the operator reads: the detail becomes the env's ``status_reason`` (store.py), the
    reason the bot's failed alert gives."""
    return EnvIssue(
        severity=IssueSeverity.error,
        title="the environment has no pod",
        detail=(
            "the environment has no pod, and the create or start it is under was issued more "
            "than the grace window ago. Its bring-up may have been interrupted before "
            "the pod was created, its pod may have gone away while KubeCoder was not watching, "
            "or its bring-up may not have run yet — KubeCoder cannot tell which from here. Retry "
            "to bring the environment back up."
        ),
        time=time,
    )


def _bring_back_failed_error(cause: str, time: datetime) -> EnvIssue:
    """The text for an env whose automatic bring-back could not be **issued** (slice 163).

    This is the one branch of the pass that may say *"KubeCoder tried"*, because it is the one that
    knows: the start is issued and this error recorded in the same call stack, so no later reader
    has to infer it. It claims nothing beyond that — the pod was observed alive under this op and is
    gone, a start was issued for it, and the start was refused with ``cause`` (the admission gate's
    own words for the refusal it is most likely to be, via ``errors.cause_text``).

    It does **not** say Retry: a retry is precisely what just happened, and the operator's action is
    to clear the cause and Start it. What the env is left in is the whole point — a pod-less env
    under a bring-up op with no recorded error is one this pass would pick up again on the next
    tick, and one the operator's card would say nothing about."""
    return EnvIssue(
        severity=IssueSeverity.error,
        title="the environment could not be brought back up",
        detail=(
            "the environment's pod went away without KubeCoder stopping it, so KubeCoder started "
            f"the environment again — and the start was refused: {cause}. KubeCoder does not try a "
            "second time. Start the environment once the cause is cleared."
        ),
        time=time,
    )


class StuckEnvService:
    """The pure stuck-env pass: walk every env folder, start the envs whose pod went away while
    nothing was watching, and record an error on the rest (D3).

    It is also the **backfill for both durable pod observations** — the pod-alive marker (slice
    082) and the last-Ready restart watermark (slice 184): it already walks every env folder and
    reads the live cache, and its startup kick runs *after* the watch has warmed that cache — so
    every env whose pod is running right now (including one that has been running since long before
    either field existed) gets observed and stamped here, on the way past."""

    def __init__(
        self,
        metadata_store: MetadataStore,
        cache: LiveCache,
        reconciler: ChangeReconciler,
        storage: StorageManager,
        env_service: EnvironmentService,
        pod_alive: PodAliveObserver,
        ready_watermark: ReadyWatermarkObserver,
        shutdown: ShutdownMark,
        *,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self._meta = metadata_store
        self._cache = cache
        self._reconciler = reconciler
        # The second observation point for both durable pod facts (the watch's change hook is the
        # first): the pod-alive marker and the last-Ready restart watermark.
        self._pod_alive = pod_alive
        self._ready_watermark = ready_watermark
        # The storage manager drives the orphan-folder sweep's removal (slice 062, D131).
        self._storage = storage
        # The environment service exposes the gate's read-only in-flight query (skip a live
        # bring-up) + the delete-resume action (re-submit an interrupted teardown).
        self._env_service = env_service
        # The process's shutdown mark (slice 217), armed at the signal and never disarmed —
        # ``shutdown.py`` holds why the signal and not the lifespan's shutdown event.
        self._shutdown = shutdown
        # Wall-clock seam (injected for tests): the grace compare measures ``clock() -
        # op_set_at``, both wall-clock datetimes, so a persisted anchor and the clock share one
        # timebase (D1). NOT monotonic — that is the watch's staleness seam, a different shape.
        self._clock = clock

    def run_pass(self) -> None:
        """Scan every env folder; stamp the pod-alive marker on each env whose pod the cache shows
        alive and the last-Ready restart watermark on each whose pod it shows Ready, and record an
        error on each genuinely stuck bring-up.

        Iterates ``list_env_ids()`` (every folder on the share, not only cached envs) because a
        create interrupted before the Service existed is on disk but never seen by the watch
        (D3). Reads pod presence from the live cache. One env's failure never aborts the rest.

        Stands down entirely — backfills, resume, judgement and sweep alike — once this process has
        been signalled to exit (module docstring)."""
        if self._shutdown.marked:
            logger.info(
                "stuck-env pass standing down: this controller has been signalled to exit, and an "
                "outgoing controller drives no environment on its way out"
            )
            return
        now = self._clock()
        for env_id in self._meta.list_env_ids():
            try:
                # The backfills, before the judgement: an env with a live pod is stamped here
                # (the only observation point a never-changing, already-running pod ever reaches —
                # it fires no watch events), and is by definition not stuck.
                self._pod_alive.observe(env_id)
                self._ready_watermark.observe(env_id)
                self._check_one(env_id, now)
            except Exception:  # noqa: BLE001 — one env's failure must not abort the pass
                logger.exception("stuck-env pass failed for env %s", env_id)
        self._sweep_orphans(now)

    def _check_one(self, env_id: str, now: datetime) -> None:
        meta = self._meta.read(env_id)
        if meta is None:
            return  # raced a delete
        if meta.op == EnvOp.delete:
            # An ``op=delete`` on disk is an interrupted teardown (a process death mid-delete — and
            # every deploy restarts the controller): resume it so the objects + LB IP are freed and
            # the folder removed, without operator action (R-004). Idempotent + not grace-gated (an
            # on-disk delete is already interrupted, not in-flight); the in-flight skip lives in
            # ``resume_delete``.
            self._env_service.resume_delete(env_id)
            return
        if not self._is_stuck(meta, now):
            return
        # THE MARKER SPLITS THE INCIDENT (``INVARIANT.md``). Every history that reaches this line
        # has the same shape — pod-less, error-free, past grace — and only the marker splits them:
        #
        #   present → the controller observed this env's pod ALIVE under this very op, it is gone
        #     now, and no error was recorded for it — either the live detector could not see it go
        #     (the pod vanished while the controller was down, so after a restart the relist never
        #     sees it and no DELETED is ever delivered), or it saw the Eviction API take it and
        #     recorded nothing by design (``departure.py``, slice 217). A scheduled node drain
        #     reaches this line by whichever route — so this branch does not record anything: it
        #     STARTS THE ENV AGAIN (:meth:`_bring_back`).
        #   absent → nothing ever saw a pod for this op, and the pass cannot know why (see
        #     :func:`_no_pod_error`), so it claims no cause and records that.
        #
        # The marker is read as it stood BEFORE this pass for any env with no live pod: the backfill
        # at the top of ``run_pass`` only ever stamps an env whose pod the warmed cache shows
        # alive — and such an env is not stuck (``_is_stuck`` requires no live pod), so it never
        # reaches here. No second observation point, and no reorder.
        if meta.pod_alive_at is not None:
            self._bring_back(env_id, meta, now)
            return
        logger.warning(
            "env %s has no pod under op=%s (%.0fs past grace, and no pod was ever observed alive "
            "under it); recording the no-pod error",
            env_id,
            meta.op,
            (now - meta.op_set_at).total_seconds() - GRACE,
        )
        # THE ONE APPEND IN THE TREE THAT CAN LAND MID-EXECUTION. ``_is_stuck`` was evaluated above
        # — outside any lock, with no epoch re-check and no second in-flight read — so a bring-up
        # picked up in the gap between that decision and this write runs its own clear (which
        # covers the queued window) and then takes this entry anyway. What bounds it is the
        # SUCCESS-side clear: ``_clear_error_on_success`` drops the error entries when that
        # bring-up lands, and the env converges ``running`` rather than latching this verdict.
        self._meta.append_issue(env_id, _no_pod_error(now))
        self._reconciler.reconcile(env_id)

    def _bring_back(self, env_id: str, meta: EnvMetadata, now: datetime) -> None:
        """Start an env whose pod went away and left no error on the record — the node-roll shape
        (slice 163, #633). The marker is what selected it: this env WAS running under this very op.

        **One attempt, and nothing remembers it.** ``start()`` records ``op=start``, and ``set_op``
        is the pod-alive marker's one clearer (``metadata.py``), so issuing the start erases the
        evidence that selected the env: a bring-up that then dies leaves it pod-less and
        marker-absent, and the next pass records :func:`_no_pod_error` rather than starting it
        again. The one-attempt rule therefore needs no counter, ledger or attempted-at field — it
        falls out of the marker's existing semantics. A *later* incident re-stamps the marker when
        the pod comes up, and is its own attempt.

        **An UNPLANNED departure the live detector sees is not this branch's.** ``departure.py``
        errors it within seconds and re-drives nothing (D154), and the env reads ``error`` on its
        card — that recorded error is what ``_is_stuck`` gates on. A **planned** one is this
        branch's: the detector records nothing for an Eviction-API departure (slice 217), so the
        marker survives and the env arrives here once the grace window has passed.

        **A start that cannot be ISSUED is recorded, never left silent.** ``start()`` re-checks
        admission before it touches the record and raises the refusal there
        (``environment_service.py``); the store and the apiserver can fail too. An env left pod-less
        under a bring-up op with **no** recorded error is one this same pass picks up again next
        tick and one whose card says nothing, so the failure is written as the bring-up op and the
        error **together**, under the store's per-env lock — the shape
        ``upgrade_roll._record_failure`` settled (``docs/lifecycle/upgrade-roll-failures.md``):
        status then derives ``error`` and the reconciler publishes it — the arrival the bot
        announces loudly. It does not reach back through ``start()`` to get there.

        The start is **submitted, not awaited** (``EnvironmentService.start`` answers its
        pre-bring-up snapshot), which is what keeps this as cheap as the walk: the pass runs inside
        the lifespan, ahead of the socket bind (``docs/architecture/startup-and-daemons.md``)."""
        logger.warning(
            "env %s has no pod under op=%s (%.0fs past grace, pod observed alive at %s) and "
            "nothing saw it go; starting it again",
            env_id,
            meta.op,
            (now - meta.op_set_at).total_seconds() - GRACE,
            meta.pod_alive_at,
        )
        try:
            self._env_service.start(env_id)
        except Exception as exc:  # noqa: BLE001 — a refused start is RECORDED, never swallowed
            # ``exc_info``: this arm records and returns, so no other logger ever sees the
            # exception; ``cause_text`` writes for the operator's card, not for here.
            logger.warning(
                "env %s: the automatic start was refused; recording the error — the env must read "
                "`error`, never a pod-less `starting` this pass picks up again next tick",
                env_id,
                exc_info=exc,
            )
            with self._meta.locked(env_id):
                self._meta.set_op(env_id, EnvOp.start)
                self._meta.append_issue(env_id, _bring_back_failed_error(cause_text(exc), now))
            self._reconciler.reconcile(env_id)

    def _is_stuck(self, meta: EnvMetadata, now: datetime) -> bool:
        """A bring-up is stuck iff op is a bring-up op (``BRINGUP_OPS`` — create/start, the same set
        the pod-alive marker is stamped under), no recorded error, no live pod, the grace window
        (measured from ``op_set_at``) has elapsed, AND no bring-up is actually in flight for it.

        Only bring-up ops: a **stop** CAN stick too (a pod wedged Terminating leaves the env in
        ``stopping``), but that is cleared by the operator-triggered Kill escape hatch (slice 051) —
        automatic rescue of a stuck stop is deliberately out of this pass's scope.

        The in-flight guard (RD-2) is *additional* to the 300s grace — and it is **defence-in-depth,
        not a guarantee**. The job slot is acquired on the **worker** thread (``env_gate.job``), so
        it covers a bring-up a pool thread has already picked up: a legitimately slow (>300s
        pre-pod) clone holds the slot for its whole run, the gate reports it in-flight, and it is
        never flagged ``error`` at the source (R-005). It covers **nothing** for a bring-up that is
        still *queued* behind the four bring-up workers — ``job_in_flight`` reports nothing in
        flight for an unbounded time — so such an env CAN be flagged past the grace window. That
        shape is bounded by the bring-up's own clear of the stored issue list at the top of its
        execution (``_bring_up``: an entry recorded while it was queued does not survive it, and the
        env converges ``running``), and :func:`_no_pod_error`'s text is careful to claim no
        bring-up state the pass cannot know.

        The no-error gate reads ``has_error`` — an ``error``-severity entry exists — not "the list
        is non-empty": an env whose only stored entry is a warning has recorded no failure, and the
        pass must still flag it if it is genuinely stuck."""
        return (
            meta.op in BRINGUP_OPS
            and not meta.has_error
            and self._cache.get_pod(meta.env_id) is None
            and (now - meta.op_set_at).total_seconds() >= GRACE
            and self._env_service.job_in_flight(meta.env_id) != JobKind.bringup
        )

    def _sweep_orphans(self, now: datetime) -> None:
        """Reap a nested env subtree ``<slug>/envs/<hash>`` carrying **no** ``metadata.json`` once
        it is older than ``GRACE`` (the backstop for a teardown interrupted after ``metadata.json``
        was removed, R-003/D131). Under the nested layout (D122) the candidate is the env-leaf dir,
        so the env-id is reconstructed via :func:`layout.env_id_from_env_path` (``path.name`` alone
        is only the ``<hash>``); ``remove_env`` then removes exactly ``<slug>/envs/<hash>/``, never
        the ``<slug>/`` parent or its ``repos/`` sibling (an empty ``<slug>/`` shell is left in
        place, Q1b).

        Age is measured off the subtree **directory mtime** — no new tunable (RD-3) — so a
        just-starting create (whose ``metadata.json`` is written before the folder, sub-millisecond
        window) is never reaped, and ``system/`` + a ``repos/`` sibling are excluded by
        ``orphan_env_dirs``. One folder's failure never aborts the sweep; ``remove_env`` raises (not
        silent) so a partial reap is logged."""
        for path in self._meta.orphan_env_dirs():
            try:
                age = now.timestamp() - path.stat().st_mtime
                if age >= GRACE:
                    env_id = layout.env_id_from_env_path(path)
                    self._storage.remove_env(env_id)
                    logger.warning(
                        "swept orphan env folder %s (%.0fs old, no metadata.json)", env_id, age
                    )
            except Exception:  # noqa: BLE001 — one folder's failure never aborts the sweep
                logger.exception("orphan sweep failed for %s", path)


class StuckEnvLoop:
    """Periodic daemon running :meth:`StuckEnvService.run_pass` (slice-007 watch-watchdog
    shape): a ``_stop`` Event, a daemon thread, a ``_stop.wait(tick)`` loop, and a
    directly-callable ``_tick_once`` for deterministic tests."""

    def __init__(self, service: StuckEnvService, *, tick: float = TICK) -> None:
        self._service = service
        self._tick = tick
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        if self._thread is not None:
            return
        logger.info("stuck-env loop starting (tick=%.0fs, grace=%.0fs)", self._tick, GRACE)
        self._thread = threading.Thread(target=self._loop, name="stuck-env", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        logger.info("stuck-env loop stopping")
        self._stop.set()

    def _loop(self) -> None:
        while not self._stop.wait(self._tick):
            self._tick_once()

    def _tick_once(self) -> None:
        try:
            self._service.run_pass()
        except Exception:  # noqa: BLE001 — a pass failure must never kill the loop
            logger.exception("stuck-env pass raised")
