"""The boot upgrade roll — restart every env left behind by the previous deployment (slice 083,
D156), or by a change of a secret it holds.

Deploying a new KubeCoder version **restarts all running environments**. That is a hard rule, not a
best effort: the controller↔worker surface has **no backwards compatibility** by policy (clean
breaking changes on internal interfaces), so an env pod running a stale worker against a newer
controller is a **broken** env, not a working one. Everything the worker ships — including the
embedded env ``CLAUDE.md`` template — propagates by the same pod recreate, which is why template
propagation needs no mechanism of its own.

The whole feature is: **at boot, compare and roll.** The chart stamps the controller's pod template
with a ``deployment`` annotation, the checksum of ``controllerConfig``; the Downward API hands it to
the controller as its own id (``Settings.deployment_id``, ``config._resolve_deployment_id``); the
composer stamps that id on every env pod it composes (``DEPLOYMENT_ID_ANNOTATION``); and this pass —
run once at boot, after the watch has warmed the cache — restarts every env whose **live pod**
carries a different id. A **missing** stamp counts as stale (a pod composed before the slice, or by
a controller that had no id), so the first deploy after the slice rolls everything once.

**An env is also behind where a secret it holds has changed.** A variable, a kubeconfig and the
samba password reach a container only at its start, so a renewed value reaches a running env by the
same pod recreate and no other way. Every pod carries a checksum of each such value, and the pass
compares them with what the cluster holds now (:func:`~.secret_checksums.changed_secrets`): one that
differs rolls the env, and so does a value the pod has no checksum of. It is the same roll, with the
same gates and the same failure posture; only the reason its lines and cards give differs
(:class:`RollReason`). An env behind on both rolls once, for the version. What cannot be compared
leaves the env up, with a warning. This pass is the only moment that looks, and an edit of a
manifest is no such change.

**The roll goes through the normal ``stop`` → ``start`` op path** — the same pod-recreate
``EnvironmentService.restart`` uses, never a raw pod delete. That is not a convenience, it is
D154's pod-delete rule (``lifecycle/stuck-env.md``, "The pod deletes"), which
names this slice: ``stop()`` records ``op=stop`` **before** it deletes the pod, and ``set_op`` is
the pod-alive marker's one clearer — so by the time the pod goes away the env holds no evidence, and
the departure detector reads a rolled pod as a **commanded** departure rather than an eviction.
Every pod removal this module performs (including the force-Kill escalation below) preserves that
property, because every one of them goes through ``EnvironmentService``, and every op there records
itself first.

**Invariant-first when a roll cannot complete** (the operator's decision, ``qa_log.md`` Q5). The
roll is tear-down-first — ``stop()`` has destroyed the pod by the time ``start()`` runs — so a
failure between the two steps must leave the env neither *quietly running a stale worker* (or on an
old secret) nor *quietly down*:

- a **failed graceful delete escalates to the force-Kill path** (``EnvironmentService.kill`` —
  D111's zero-grace escape hatch, which exists for exactly this wedge) rather than wedging the env
  in ``stopping`` with the stale worker alive, a state the automatic stuck-env pass deliberately
  never re-drives (``stuck_env.py``);
- **any env the roll leaves not-running is left under a bring-up op with a recorded error**, so it
  derives ``error``, which the bot announces loudly.

The bring-up op there is load-bearing, and it is the one trap in this module: ``derive_status``
consults the recorded error **only** under a bring-up op — with ``op=stop`` it answers
``stopping``/``stopped`` *before* the error is ever read (``status.py``), so an error recorded under
``op=stop`` would be **invisible** and the env would read as a plain, silent ``stopped``. And the
failure path must **not** reach for ``start()`` to get to a bring-up op: it clears the error,
re-checks admission and submits a bring-up which — against a still-alive stale pod — hits
``create_pod``'s live-pod no-op and converges the env back to ``running`` **with the stale worker**,
which is exactly the lie Q5 forbids. So the failure is recorded straight on the store (``set_op`` +
``append_issue`` + reconcile — the shape ``EnvironmentService._record_error`` already uses).

Worst case is therefore an env that is **down and loudly reported**, never one quietly running a
stale worker. Visibility is otherwise **logging plus the state changes the ``stop``/``start`` ops
already publish**: no new notification surface, no new frame kind, no wire-contract change
(``qa_log.md`` Q3).

That guarantee is bought with a **recorded** error, so it holds while the metadata store is
writable — a store that cannot be written records nothing, for this pass or any other. What each
kind of failed write leaves behind (``starting``, ``stopped``/``stopping``, or, on a triple fault,
a live stale ``running``) is spelled out on ``_record_failure``, together with the one loud line
that is the whole of what the roll can still do about it.

**The one env the pass may leave stale — and it is loud too.** Gate 3 skips an env that already has
an async job in flight (the roll never fights a live job, and never re-drives an env converging
down). If that env is *behind*, the pass returns with it still running the previous deployment's
worker, or on the old secret: the invariant's single, named exception. It is not silent — the skip
logs at **warning**, per env, and is counted apart from the benign skips.

**A leased env is stopped, never rolled** (slice 240, ruling D1). A pod carrying a timer overflow
lease (``OVERFLOW_LEASE_ANNOTATION``) belongs to a run, and at boot no run is in flight: a restart
ends each one ``failed / controller-restarted`` and nothing resumes it. ``stop_leased`` stops every
such env before the roll walks; a leased pod the roll still reaches — that stop failed — gets the
roll's tear-down without the ``start()``. Neither stop lists sessions or writes a forced-stop record
on the timer (ruling B1).

**Idempotent by construction.** After a roll the env's new pod carries the current id and the
checksums of the values it started with, so a second boot on the same deployment and the same
secrets rolls nothing; a controller OOM / crash-loop / in-place container restart keeps the **same**
pod and therefore the **same** id, so it too rolls nothing — which is the whole reason the trigger
is a compare and not an unconditional roll on every controller start (Q1).
"""

from __future__ import annotations

import logging
from collections import Counter
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum
from typing import TYPE_CHECKING

from kubecoder_contracts import EnvIssue, IssueSeverity

from .change_reconciler import ChangeReconciler
from .errors import cause_text
from .k8s import K8sClient
from .live import LiveCache, LivePod, PodLiveness, pod_liveness
from .metadata import (
    BRINGUP_OPS,
    METADATA_FILENAME,
    QUARANTINE_FILENAME,
    EnvMetadata,
    EnvOp,
    MetadataStore,
)
from .secret_checksums import changed_secrets
from .status import derive_status

if TYPE_CHECKING:
    from .environment_service import EnvironmentService

logger = logging.getLogger(__name__)

# What a pod with no stamp is called in the log — a pre-slice pod, or one composed by a controller
# that had no id. It is *stale* like any other mismatch, but there is no old id to print, and an
# empty string in the log line would read as a bug rather than as a fact.
UNSTAMPED = "unstamped"


class _Outcome(StrEnum):
    """What the pass did with one env — the summary line's reason classes (CT-14/CT-15).

    Every skip names **which gate** declined it, because "the pass rolled nothing" is the one
    outcome an operator must be able to tell apart from "the pass did not run": a missed roll is
    precisely the correctness hole this slice closes.
    """

    rolled = "rolled"
    secret_rolled = "secret-rolled"  # rolled for a changed secret alone, the version current
    failed = "failed"
    not_running = "not-running"  # gate 1: no pod, a terminating pod, or a failed corpse
    converging_down = "converging-down"  # gate 2: op=stop / op=delete — never re-driven
    # Gate 3 splits in two, because the env behind it has a LIVE pod: a skipped env whose pod is
    # already current loses nothing, while a skipped env that is BEHIND is the invariant's one
    # exception — the pass returns leaving it on the previous deployment's worker or on an old
    # secret. The two must never share a bucket.
    job_in_flight = "job-in-flight"  # gate 3, pod already current: a benign skip
    stale_job_in_flight = "left-stale"  # gate 3, env BEHIND: skipped, still stale — warned about
    current = "already-current"  # gate 4: this deployment's id, and no secret changed since
    # Gate 5: the record is the poison-record repair's stand-in (slice 063). Like the gate-3 stale
    # skip this leaves an env behind, so it never shares a bucket with the benign skips.
    quarantined = "record-corrupt"
    # The pod carries a timer overflow lease: torn down, never brought back (slice 240).
    lease_stopped = "lease-stopped"


@dataclass(frozen=True)
class RollReason:
    """Why the pass rolls an env, in the words its log lines and the cards it records give. Each
    field is the part of a sentence that the two reasons do not share."""

    outcome: _Outcome
    rolling_for: str  # the log: "rolling for …"
    still: str  # the log, of a pod that stays up: "is still …"
    title: str  # the cards' title: "could not be restarted for …"
    restarting: str  # the refused start's card: "was being restarted …"
    undeletable: str  # the undeletable pod's card: "… could not delete this pod"
    may_still_be: str  # the same card: "It may still be …"


NEW_VERSION = RollReason(
    outcome=_Outcome.rolled,
    rolling_for="a new deployment",
    still="running a worker from the previous KubeCoder deployment",
    title="the new KubeCoder version",
    restarting="onto a newly deployed KubeCoder version",
    undeletable="a KubeCoder upgrade",
    may_still_be="running the old worker against the new controller",
)

CHANGED_SECRET = RollReason(
    outcome=_Outcome.secret_rolled,
    rolling_for="a changed secret",
    still="running on the old value of a changed secret",
    title="a changed secret",
    restarting="because a secret it holds has changed",
    undeletable="a restart for a changed secret",
    may_still_be="running on the old value",
)


@dataclass(frozen=True)
class _Behind:
    """An env that is behind: the reason, and what the pass read that shows it, for the log."""

    reason: RollReason
    evidence: str


def _start_refused_error(reason: RollReason, cause: str, time: datetime) -> EnvIssue:
    """The env's pod is **gone** and it could not be started again — most plausibly the admission
    409, since the deploy that lowers ``maxEnvironments`` is exactly the deploy that fires the roll.

    Without this record the env would sit at ``op=stop`` with no pod and derive a silent
    ``stopped``: a running env taken down and left down, indistinguishable from an operator
    ``/stop`` and carrying no notification at all. That is the end-state Q5 forbids.

    Both this detail and :func:`_undeletable_pod_error`'s are held short enough to leave a
    :data:`errors.CAUSE_CAP`-length ``cause`` room inside the bot's 400-char per-entry clamp
    (``render._ISSUE_DETAIL_BUDGET``) — pinned with every other producer in the bot's
    ``test_issue_detail_budgets_crossapp``. The cap counts RAW characters where that clamp counts
    RENDERED ones, so a cause dense in ``<``/``&``/quotes still overruns it (a full-cap quoted
    ApiException message reaches 411); what the clamp elides then is the middle, never the closing
    sentence. There is no headroom here to spend."""
    return EnvIssue(
        severity=IssueSeverity.error,
        title=f"the environment could not be restarted for {reason.title}",
        detail=(
            f"the environment was being restarted {reason.restarting}: its pod was removed, but it "
            f"could not be started again — {cause}. The environment is down and will not come back "
            "on its own; Start it once the cause is cleared."
        ),
        time=time,
    )


def _undeletable_pod_error(reason: RollReason, cause: str, time: datetime) -> EnvIssue:
    """The pod could not be deleted — not gracefully, and not by the force-Kill escalation either —
    so it **may still be running** what the roll was to replace.

    The action is the one thing the operator cannot guess: a plain Retry/Start is a **no-op**
    against a live same-named pod (``create_pod`` leaves it in place, ``k8s.py``), so only **Kill +
    Start** replaces it. The message says so."""
    return EnvIssue(
        severity=IssueSeverity.error,
        title=f"the environment could not be restarted for {reason.title}",
        detail=(
            f"{reason.undeletable} could not delete this pod, not even by force ({cause}). It may "
            f"still be {reason.may_still_be}. Kill the environment and then Start it: a plain "
            "Start cannot replace a pod that is still there."
        ),
        time=time,
    )


def _unrecorded_state(meta: EnvMetadata, pod: LivePod | None, reason: RollReason) -> str:
    """What an env whose failure could **not** be recorded is actually left reading — the half of
    the loud line the operator acts on, so every state it names must be one that still holds when
    they get to it, or one the same sentence says is about to change (the pod-less bring-up cell
    names ``starting`` and promises the stuck-env pass's own error in the next clause).

    **Nothing here is inferred from what the roll tried to do.** ``meta`` is the env's record *read
    back off the share after the failed write*, and the status is then derived from it through the
    one pure function every other reader of an env answers from — the same four arguments
    ``store.py`` passes when it projects an ``Environment`` for the API and the bot::

        derive_status(meta.op, pod, meta.restarts_at_last_ready, errored=meta.has_error)

    ``has_error`` is the tree's one *"this env has recorded a failure"* predicate (``metadata.py``):
    an ``error``-severity entry in the stored issue list, never merely a non-empty list — a warning
    is not a failure and must not derive ``error`` here any more than it does in ``store.py``.

    Every earlier version of this line reconstructed the state from a subset of those arguments and
    was wrong about some cell of it: the op it *meant* to write rather than the one on disk, a pod
    assumed Ready, an ``errored=False`` that ignored an error the env was carrying. Read the record,
    do not model it — the roll's ``stop``/``kill`` now drop the errors an env arrives with (slice
    111), but an out-of-band recorder can still append one across the pass, and this line answers
    from what is on the share either way.

    The pod is classified through :func:`pod_liveness`, the tree's one alive/terminating/failed
    predicate (``live.py``) — a delete that reached the API server and *then* failed the client
    leaves a **terminating** pod, which is on its way out and must not be reported as a stale worker
    still serving traffic.

    Who, if anyone, will clean this up is read off the same record and against the stuck-env
    pass's own predicate, ``stuck_env._is_stuck``. Two consequences the line must get right,
    because they pull in opposite directions: an env still holding an **older** error is one
    *nothing* in the system will ever revisit (saying "the pass will flag it" of it is the false
    promise this function exists to stop making) — while an env whose pod is merely **terminating**
    *does* self-heal,
    because that pod finishes going and the env then satisfies that predicate exactly like a
    pod-less one. So the question is not "is there a pod right now" but **"where is this env
    settling"**; a corpse settles nowhere (it stays in the cluster, and the pass never looks at an
    env that has a pod)."""
    liveness = pod_liveness(pod)
    if liveness is PodLiveness.alive:
        where = (
            "with its old pod STILL UP — neither the graceful delete nor the force-Kill removed "
            f"it — so this environment is still {reason.still}"
        )
    elif liveness is PodLiveness.terminating:
        where = (
            "with the pod neither delete could remove now TERMINATING — the delete reached the API "
            "server even though the call came back an error — so it is on its way out and this env "
            "will settle POD-LESS on its own"
        )
    elif liveness is PodLiveness.failed:
        where = (
            "with the pod neither delete could remove now a FAILED corpse — it runs no worker, but "
            "it is still there and nothing removes it on its own"
        )
    else:
        where = "with no pod"
    # The error card the operator is looking at is NOT about this failure: this failure is the one
    # that could not be written. Saying so is the difference between a stale error card that reads
    # as the diagnosis and one the operator knows to distrust.
    stale_error = (
        " The error it shows is an OLDER one, from an earlier incident — this failure was never "
        "recorded on it."
        if meta.has_error
        else ""
    )
    # Mirrors ``stuck_env._is_stuck`` (``stuck_env.py``), which is the predicate that decides.
    settles_pod_less = liveness in {PodLiveness.absent, PodLiveness.terminating}
    if settles_pod_less and meta.op in BRINGUP_OPS and not meta.has_error:
        when = (
            "once its pod has finished going away and the grace window elapses"
            if pod is not None
            else "once the grace window elapses"
        )
        rescue = (
            f"The stuck-env pass will flag it with its own generic no-pod error {when}: a pod-less "
            "bring-up env carrying no recorded error is precisely what it looks for. So this one "
            "does heal — in the stuck-env pass's words rather than the roll's."
        )
    else:
        rescue = (
            "NOTHING in the system will revisit it — the stuck-env pass only ever touches an "
            "env that "
            "settles POD-LESS, under a bring-up op AND carrying no error. Nothing but you will "
            "bring it back."
        )
    # No status word in the TERMINATING cell: a terminating pod is still a PRESENT pod to
    # ``derive_status`` (``status.py``), so it names what the dying pod still projects — true for
    # the seconds it takes to go, in a sentence whose every other clause is about where the env
    # settles. The statuses the other cells name are the ones their envs keep.
    if liveness is PodLiveness.terminating:
        reads = "It is left"
    else:
        status = derive_status(meta.op, pod, meta.restarts_at_last_ready, errored=meta.has_error)
        reads = f"It reads `{status}`"
    return f"{reads} {where}.{stale_error} {rescue}"


class UpgradeRollService:
    """The one-shot boot pass: restart every env whose live pod carries an older (or absent)
    deployment stamp, or started with another value of a secret than the cluster holds now.

    Wired into the app lifespan **after the watch has warmed the cache** (mandatory — the pass reads
    pod state from the live cache, and an unwarmed cache shows every env pod-less, so the pass would
    silently roll **nothing**) and **after the one-shot stuck-env kick** (so that pass judges
    "stuck" against the pre-roll world). It is the lifespan's one **background** pass: O(fleet) work
    runs behind uvicorn's socket bind, so the controller answers probes while it rolls, and the
    subscriber set converges through ``on_env_changed``. See ``architecture/wiring.md``.

    It returns as soon as the ops are issued: ``start()`` submits the bring-up on the existing
    executor, and that bring-up rides the pod's termination grace exactly as ``/restart``
    does (``create_pod``'s being-deleted 409 → ``wait_for_pod_gone`` → recreate). The pass does not
    wait for the envs to come back."""

    def __init__(
        self,
        metadata_store: MetadataStore,
        cache: LiveCache,
        reconciler: ChangeReconciler,
        env_service: EnvironmentService,
        k8s: K8sClient,
        *,
        deployment_id: str,
    ) -> None:
        self._meta = metadata_store
        self._cache = cache
        self._reconciler = reconciler
        # The roll drives the NORMAL ops (stop / kill / start) — it never touches a pod directly,
        # and there is no second restart primitive (CT-08). It also reads the gate's in-flight
        # query (gate 3).
        self._env_service = env_service
        # Reads the Secrets the pods started from, and nothing else: pod state is the cache's.
        self._k8s = k8s
        # This controller's own identity (``Settings.deployment_id``): opaque, compared never
        # parsed, and never empty (a missing/blank env var degrades to a fresh per-process id, i.e.
        # to "roll every env on every start" — wasteful, but never stale).
        self._deployment_id = deployment_id

    def stop_leased(self) -> None:
        """Stop every env whose pod carries a timer overflow lease, alive or a dead corpse (slice
        240, ruling D1): at boot each lease has lost its run. A plain ``stop`` whatever the env's
        sessions — no session read, no forced-stop record (ruling B1). A terminating pod is already
        going, an env under ``op=delete`` belongs to its teardown, and a quarantined env is left as
        gate 5 leaves it.

        Runs after the watch has warmed the cache (an unwarmed cache shows no pod, so it would stop
        nothing) and before :meth:`roll`. One env's failure is logged and the pass moves on; the
        roll tears down a stale leased pod this pass left (:meth:`_roll_one`)."""
        for env_id in sorted(self._cache.running_env_ids()):
            pod = self._cache.get_pod(env_id)
            if (
                pod is None
                or pod.overflow_lease is None
                or pod_liveness(pod) is PodLiveness.terminating
            ):
                continue
            try:
                meta = self._meta.read(env_id)
                if meta is None or meta.op is EnvOp.delete:
                    continue
                # Gate 5's invariant: a stop clears the poison-record repair's quarantine marker
                # and error, so the fault would go invisible.
                if meta.quarantined_at is not None:
                    logger.warning(
                        "env %s: NOT stopped — its pod carries the overflow lease of timer %s, but "
                        "its %s was corrupt and this record is the repair's stand-in; a stop would "
                        "clear the quarantine error. Stop it yourself once you have dealt with the "
                        "record.",
                        env_id,
                        pod.overflow_lease,
                        METADATA_FILENAME,
                    )
                    continue
                logger.info(
                    "env %s: its pod carries the overflow lease of timer %s, whose run the "
                    "controller restart ended; stopping it",
                    env_id,
                    pod.overflow_lease,
                )
                self._env_service.stop(env_id)
            except Exception:  # noqa: BLE001 — one env's failure must never abort the pass
                logger.exception(
                    "env %s: the startup stop of its overflow-leased pod failed; the pass moves on",
                    env_id,
                )

    def roll(self) -> None:
        """Walk every env folder on the share; restart each one running a pod this deployment did
        not compose, or one that holds an old value of a secret.

        **Per-env containment, and containment means *contained and recorded*** (CT-14): one env's
        failure is logged and the pass moves on to the next — a pass-level failure must never take
        the controller's startup down — but the two failures that can leave an env *half-rolled* are
        recorded on the env (``_tear_down`` / ``_restart``), never merely swallowed.

        The catch-all below is the pass-level **backstop**, and reaching it is *not* proof that the
        env is untouched. Most exceptions that land here were thrown *before* any mutation (an
        unreadable record, a vanished folder) and do leave the env exactly as it was — but an env
        can also reach it with its **pod already gone**: ``_record_failure`` reconciles outside its
        own guard, so a raise from that reconcile arrives here *after* the failure was written. The
        one leg that leaves an env half-rolled with **nothing recorded on it** — a metadata-store
        write that fails after ``stop()`` destroyed the pod — is caught where it happens and says so
        in its own loud line (``_record_failure``); it never reaches this generic one."""
        outcomes: Counter[_Outcome] = Counter()
        for env_id in self._meta.list_env_ids():
            try:
                outcomes[self._roll_one(env_id)] += 1
            except Exception:  # noqa: BLE001 — one env's failure must never abort the pass
                logger.exception("boot roll failed for env %s; the pass moves on", env_id)
                outcomes[_Outcome.failed] += 1
        # The stale-and-skipped envs (gate 3 on an env that is behind, gate 5 on a repaired record)
        # are deliberately NOT in this total: a skip that leaves an env behind is the invariant's
        # exception and gets its own term on the line, so it can never be absorbed into the benign
        # `already-current` count.
        skipped = (
            outcomes[_Outcome.not_running]
            + outcomes[_Outcome.converging_down]
            + outcomes[_Outcome.job_in_flight]
            + outcomes[_Outcome.current]
        )
        # The stale term is appended only when there IS one. On the 100%-of-the-time path it would
        # otherwise read "0 LEFT STALE … see the warnings above" and send the operator hunting for
        # warnings that were never emitted — the exact species of dishonest record this task exists
        # to remove.
        left_stale = outcomes[_Outcome.stale_job_in_flight]
        stale_term = (
            f", {left_stale} LEFT STALE (a job was already in flight for them — see the warnings "
            "above)"
            if left_stale
            else ""
        )
        quarantined = outcomes[_Outcome.quarantined]
        quarantined_term = (
            f", {quarantined} LEFT STALE (their {METADATA_FILENAME} was corrupt and the record is "
            "the repair's stand-in — see the warnings above)"
            if quarantined
            else ""
        )
        lease_stopped = outcomes[_Outcome.lease_stopped]
        lease_term = (
            f", {lease_stopped} stopped instead (their pod carried a timer overflow lease)"
            if lease_stopped
            else ""
        )
        secret_rolled = outcomes[_Outcome.secret_rolled]
        secret_term = (
            f", {secret_rolled} restarted for a changed secret (named above)"
            if secret_rolled
            else ""
        )
        # The summary is emitted even when nothing rolled — a pass that rolls nothing must still be
        # visibly a pass that RAN (CT-14).
        logger.info(
            "upgrade roll (deployment %s): %d environment(s) considered, %d rolled, %d failed, "
            "%d skipped (%d not running, %d converging down, %d with a job in flight, "
            "%d already current)%s",
            self._deployment_id,
            sum(outcomes.values()),
            outcomes[_Outcome.rolled],
            outcomes[_Outcome.failed],
            skipped,
            outcomes[_Outcome.not_running],
            outcomes[_Outcome.converging_down],
            outcomes[_Outcome.job_in_flight],
            outcomes[_Outcome.current],
            secret_term + stale_term + quarantined_term + lease_term,
        )

    def _roll_one(self, env_id: str) -> _Outcome:
        """**The predicate** (CT-09) — an env is rolled iff **all five** gates hold. They are stated
        here, once, and each one is an acceptance criterion rather than an implementation detail."""
        # Gate 1 — its pod is ALIVE: present, not terminating, not a failed corpse. Read off the
        # warmed live cache through 082's single alive/terminating/failed predicate (``live.py``),
        # never a second hand-rolled one. So: a **stopped** env has no pod and is not rolled; an env
        # whose bring-up died with the previous controller process has no pod either (there is
        # nothing stale to roll — the next pod created for it carries the current id, and it belongs
        # to the stuck-env pass); a **terminating** pod is already going; and a **failed** corpse
        # runs no worker at all (082's Retry / stuck-env paths replace it, composed under the
        # current id).
        pod = self._cache.get_pod(env_id)
        if pod is None or pod_liveness(pod) is not PodLiveness.alive:
            return _Outcome.not_running
        # What gate 4 judges is a fact about that pod, and it is read HERE, ahead of the record:
        # comparing secrets takes k8s reads, and the gates in between say what the env is doing now,
        # so nothing slow may stand between them and the restart.
        behind = self._behind(env_id, pod)
        meta = self._meta.read(env_id)
        if meta is None:
            return _Outcome.not_running  # the folder raced away under a delete
        # Gate 2 — its recorded op is a BRING-UP op (create | start). This is what excludes every
        # env **converging down** — ``op=stop`` (stopping) and ``op=delete`` (being torn down) — and
        # an env converging down is NEVER re-driven: a roll that "restarted" it would fight the very
        # teardown it is under. Same set as the stuck-env pass's (``BRINGUP_OPS``), one definition.
        #
        # Note what this gate does NOT exclude: an env in **error** whose pod is still ALIVE. Its
        # status is ``error`` (a recorded error wins over the pod) but a live pod means a live,
        # STALE worker — the exact skew this slice closes — and nothing else would ever replace that
        # pod, because a ``/start`` against a live same-named pod leaves the pod in place. It is
        # rolled; ``start()`` clears the recorded error and re-drives, and if the bring-up fails
        # again the error is re-recorded (CT-10). The one error env that is NOT re-driven is one
        # whose error is the poison-record repair's own — gate 5.
        if meta.op not in BRINGUP_OPS:
            return _Outcome.converging_down
        # Gate 3 — no async job is in flight for it. It sits BEFORE gate 4 and stays there: however
        # far behind it is, an env with a live job is not rolled. That only decides which of the two
        # skips this is — benign, or the invariant's loud exception.
        if self._env_service.job_in_flight(env_id) is not None:
            return self._skip_in_flight(env_id, behind)
        # Gate 4 — it is behind: on the version, or on a secret (:meth:`_behind`).
        if behind is None:
            return _Outcome.current
        # Gate 5 — its record is the env's OWN, not the poison-record repair's stand-in (slice 063).
        # A rolled env is torn down and re-driven off what its record says, and a reseeded record
        # says nothing the controller read: its ``repo`` may be ``unknown/unknown``, so the bring-up
        # would clone a repository that does not exist — and ``start()``'s issue clear would erase
        # the quarantine error on the way, so the fault would go invisible again inside the same
        # boot that found it (the baseline meets the corruption, then this pass runs). Gate 2 is
        # what makes this reachable at all: an env in ``error`` with a live pod is deliberately
        # rolled, and a repaired env is exactly that. The operator's own op clears the marker.
        if meta.quarantined_at is not None:
            return self._skip_quarantined(env_id, behind)
        if pod.overflow_lease is not None:
            return self._stop_leased_one(env_id, pod.overflow_lease, behind.reason)
        return self._restart(env_id, behind)

    def _behind(self, env_id: str, pod: LivePod) -> _Behind | None:
        """What the env's running ``pod`` is behind on, or ``None`` for a pod that is current.

        **The version first**: its stamped deployment id differs from this controller's own. A
        MISSING stamp counts as stale (a pre-slice pod, or one composed by a controller that had no
        id), and the log says "unstamped" rather than printing an empty old id. The new pod starts
        with the current secrets too, so they are not compared then.

        **Then the secrets** the pod read at its start, as the pod itself names them, whatever the
        manifest on the share says by now."""
        if pod.deployment_id != self._deployment_id:
            stamp = pod.deployment_id if pod.deployment_id else UNSTAMPED
            return _Behind(
                NEW_VERSION,
                f"its pod was composed by {stamp}, this controller is {self._deployment_id}",
            )
        changed = changed_secrets(self._k8s, env_id, pod)
        if changed:
            return _Behind(
                CHANGED_SECRET,
                f"its pod did not start with what the cluster holds now of {', '.join(changed)}",
            )
        return None

    def _skip_quarantined(self, env_id: str, behind: _Behind) -> _Outcome:
        """Gate 5 declined the env — and, like the gate-3 stale skip, that leaves a live pod that is
        behind. The operator has to be told, at **warning**, naming the env, what it is behind on
        and what to do: the roll cannot repair a record, and re-driving the env off the stand-in
        would destroy the running pod for a bring-up that has no real repo to clone."""
        logger.warning(
            "env %s: NOT rolled — its %s was corrupt and this record is the repair's stand-in, not "
            "the environment's own, so the roll will not tear its pod down and re-drive it off "
            "invented identity. This environment is still %s: %s. Repair %s on the share (the "
            "corrupt bytes are kept beside it as %s) and Start it, or delete the environment",
            env_id,
            METADATA_FILENAME,
            behind.reason.still,
            behind.evidence,
            METADATA_FILENAME,
            QUARANTINE_FILENAME,
        )
        return _Outcome.quarantined

    def _skip_in_flight(self, env_id: str, behind: _Behind | None) -> _Outcome:
        """Gate 3 declined the env — and *which* skip that is depends on whether it is behind.

        An env that is current would not have been rolled anyway: nothing is lost, and the skip
        stays **quiet**. One that is **behind** is the roll's one exception to its own invariant:
        the pass returns and that env is still running the previous deployment's worker, against a
        controller that has no backwards compatibility with it, or still on the old secret. Nothing
        else will replace that pod on its own, so the operator has to be told — at **warning**,
        naming the env, what it is behind on and the consequence."""
        if behind is None:
            return _Outcome.job_in_flight
        logger.warning(
            "env %s: NOT rolled — an async job was already in flight for it and the boot roll "
            "never fights a live job. This environment is still %s, and the roll did not replace "
            "its pod: %s. Stop it and then Start it once the job has finished (a bare Start cannot "
            "replace a pod that is still there)",
            env_id,
            behind.reason.still,
            behind.evidence,
        )
        return _Outcome.stale_job_in_flight

    def _stop_leased_one(self, env_id: str, timer_id: str, reason: RollReason) -> _Outcome:
        """The env's pod carries a timer overflow lease that :meth:`stop_leased` did not clear:
        tear it down and leave it down — a leased env is never restarted (slice 240, ruling D1)."""
        logger.warning(
            "env %s: NOT rolled — its pod carries the overflow lease of timer %s, and a leased "
            "environment is never restarted; stopping it instead",
            env_id,
            timer_id,
        )
        return _Outcome.lease_stopped if self._tear_down(env_id, reason) else _Outcome.failed

    def _restart(self, env_id: str, behind: _Behind) -> _Outcome:
        """``stop()`` → ``start()``: the same pod-recreate path ``EnvironmentService.restart``
        uses. NOT a raw pod delete (CT-08)."""
        reason = behind.reason
        logger.info("env %s: rolling for %s — %s", env_id, reason.rolling_for, behind.evidence)
        if not self._tear_down(env_id, reason):
            return _Outcome.failed
        try:
            # The bring-up is submitted, not awaited: it runs on the existing executor and rides the
            # old pod's termination grace (``create_pod``'s being-deleted 409 →
            # ``wait_for_pod_gone`` → recreate). A pod wedged Terminating past that cap re-raises
            # the 409 there, and ``_bring_up`` records an error under ``op=start`` — the same
            # end-state as below, through the existing path.
            self._env_service.start(env_id)
        except Exception as exc:  # noqa: BLE001 — a refused restart is RECORDED, never swallowed
            # ``exc_info``: the arm returns instead of re-raising, so no other logger will ever see
            # this exception — and an internal fault contributes no words to the record below, only
            # a pointer to this traceback (``errors.CAUSE_UNKNOWN``).
            logger.warning(
                "env %s: the boot roll removed the pod but the restart was refused; "
                "recording the error — the env must read `error`, never a silent `stopped`",
                env_id,
                exc_info=exc,
            )
            # ``pod=None``: ``stop()`` succeeded, so the pod the env is left with is *no pod*. Not
            # read back off the cache — the DELETED event may not have landed yet, and deriving from
            # a pod that is already on its way out would name a state that no longer exists.
            self._record_failure(
                env_id,
                _start_refused_error(reason, cause_text(exc), datetime.now(UTC)),
                pod=None,
                reason=reason,
            )
            return _Outcome.failed
        return reason.outcome

    def _tear_down(self, env_id: str, reason: RollReason) -> bool:
        """Take the stale pod down: ``stop()``, escalating to the force-Kill path if its graceful
        delete fails. Returns whether the roll may continue to ``start()``.

        Both ops record ``op=stop`` **before** they touch the pod, so both are **commanded**
        departures — the escalation preserves D154's rule exactly as the plain stop does. Without
        the escalation a failed delete would leave the env wedged in ``stopping`` **with the stale
        worker still running** (the stuck-env pass deliberately never re-drives a stuck stop; only
        the operator's Kill clears it) — the precise state this slice exists to eliminate."""
        try:
            self._env_service.stop(env_id)
            return True
        except Exception as exc:  # noqa: BLE001 — a wedged delete escalates; it never wedges the env
            # ``exc_info``: a force-Kill that then succeeds ends in a roll, so this traceback is
            # the only record the graceful delete ever failed. The log takes the exception itself —
            # ``cause_text`` writes for the operator's card, not for here.
            logger.warning(
                "env %s: the boot roll's graceful pod delete failed; escalating to the "
                "force-Kill path",
                env_id,
                exc_info=exc,
            )
        try:
            self._env_service.kill(env_id)
        except Exception as exc:  # noqa: BLE001 — the pod may still be alive and stale → RECORD it
            cause = cause_text(exc)
            logger.exception(
                "env %s: the boot roll's force-Kill escalation also failed; the pod may still be "
                "%s — recording the error",
                env_id,
                reason.still,
            )
            # The pod BOTH deletes failed to remove, as the watch last saw it — the loud line words
            # itself off this pod, cell by cell (`_unrecorded_state`).
            # Re-read rather than reused from gate 1: if the delete in fact landed and only the
            # response failed, the cache says so and the message must not claim a pod that is gone.
            self._record_failure(
                env_id,
                _undeletable_pod_error(reason, cause, datetime.now(UTC)),
                pod=self._cache.get_pod(env_id),
                reason=reason,
            )
            return False
        logger.info(
            "env %s: the force-Kill escalation cleared the stale pod; continuing the roll", env_id
        )
        return True

    def _record_failure(
        self, env_id: str, error: EnvIssue, *, pod: LivePod | None, reason: RollReason
    ) -> None:
        """Leave the env under a **bring-up op** with the error recorded, then reconcile — so status
        derives ``error`` and the reconciler publishes it — the arrival the bot announces loudly.

        ``pod`` is the pod the env is **left with**, which only the caller knows: ``None`` from
        ``_restart`` (``stop()`` took it down), and the live one from ``_tear_down`` (neither delete
        could). It is used only to name the state the env really ends in when the record itself
        fails, and ``reason`` to say what a pod still up there runs — claims the loud line must not
        have to guess at.

        ``op=start`` is the honest marker: the env's *desired* state is running, and only a bring-up
        op makes ``derive_status`` consult the recorded error at all (``status.py`` — with
        ``op=stop`` it answers ``stopping``/``stopped`` before the error is ever read, so the error
        would be invisible and the env would read as a silent ``stopped``).

        The pair is written under the store's per-env lock (``MetadataStore.locked``), so a
        concurrent mutator cannot land between the op and the error and leave the env under a
        bring-up op with no error — the one interleaving that would re-open the silent-``stopped``
        hole. It does **not** go through ``start()``: that clears the error, re-checks admission and
        submits a bring-up that, against a still-alive stale pod, converges the env back to
        ``running`` with the stale worker.

        **The store write never raises out of here — and what a failed one leaves behind is not
        pretty, so it is stated exactly.** The lock makes the two writes *serialised*, not
        **atomic**: each is its own read-modify-write on disk, and a non-``KeyError`` store failure
        (an IO error on the share) leaves the env wherever it hit.

        - **``set_op`` landed, ``append_issue`` did not** → ``op=start`` with **no error**. Pod gone
          (the refused-``start()`` leg): the env derives ``starting`` — *not* ``stopped`` — and goes
          on counting against admission until the **stuck-env pass** picks it up: a pod-less
          bring-up env past ``GRACE`` with no recorded error is flagged there with that pass's own
          *generic* no-pod error (``stuck_env.py``), so it lands in ``error`` with the loud event —
          minutes late, and in its words rather than this module's. Pod still **alive** (the
          un-deletable-pod leg): the env derives ``running`` if that stale pod is Ready and
          ``starting`` if it is not — either way a quiet, live stale worker, the thing this module
          exists to prevent. It takes a triple fault to get there (graceful delete failed,
          force-Kill failed, store write failed), nothing else will catch it, and the log below is
          the only thing that says so.
        - **``set_op`` did not land** → ``op=stop`` with no error → ``stopped`` (pod gone) or
          ``stopping`` (pod alive), and neither is ever revisited — the stuck-env pass deliberately
          never re-drives a stuck stop.

        (An env that arrived **already carrying an error** — CT-10's live-stale-pod-in-``error``,
        which the roll rolls — does **not** carry it past the roll's own ``stop``/``kill``: both
        drop the ``error`` entries (``EnvironmentService._clear_error_on_stop``, slice 111). What
        that buys this leg is that the wreckage holds at most the roll's own failure, never an older
        one masquerading as the diagnosis. It is still not a safe assumption — an out-of-band
        recorder can append across the roll — and the store **appends**, so a failure joins whatever
        stands rather than replacing it; ``status_reason`` then shows the newest.)

        Which is why the **op is written first**: a landed ``op=start`` is the only thing that lets
        the stuck-env backstop rescue the common (pod-gone, error-free) leg at all, where an env
        left at ``op=stop`` would be inert and unlooked-at forever. What no ordering can buy is a
        *recorded* error — a metadata store that cannot be written can hold no posture at all
        (``EnvironmentService._record_error`` guards exactly the same way, and this module does not
        invent a retry or a rollback for a failing store). So the one thing this leg must never be
        is **quiet** — and the loud line does not *narrate* the table above, it **reads the record
        back** and derives the state from it (:meth:`_left_reading` → :func:`_unrecorded_state`).
        The table says what each failed write leaves; the line says what this env is really left in.
        Telling an operator "it reads ``starting``, the pass will flag it" about an env that really
        reads ``stopped`` — or ``error`` — and that nothing will ever revisit is worse than saying
        nothing.

        (The ``reconcile`` below is outside that guard: by then the failure IS recorded and the env
        already derives ``error``, so a raise from it is a missing *event*, not a missing *record* —
        it lands in ``roll()``'s backstop.)"""
        try:
            with self._meta.locked(env_id):
                self._meta.set_op(env_id, EnvOp.start)
                self._meta.append_issue(env_id, error)
        except KeyError:  # the folder raced away under a delete — there is nothing to record on
            logger.warning(
                "env %s: the env folder is gone; the failed roll has nothing to record on", env_id
            )
            return
        except Exception:  # noqa: BLE001 — a failing store cannot be worked around; it is REPORTED
            logger.exception(
                "env %s: the boot roll failed for this environment AND the failure could not be "
                "recorded on it — the metadata store write did not land, so the environment is "
                "UNRECORDED: this failure is on no card and fires no notification. %s Once the "
                "metadata store is healthy, Kill it and then Start it",
                env_id,
                self._left_reading(env_id, pod, reason),
            )
            return
        self._reconciler.reconcile(env_id)

    def _left_reading(self, env_id: str, pod: LivePod | None, reason: RollReason) -> str:
        """The state clause of the loud line above: **read back**, never reconstructed.

        The record is fetched from the share *after* the failed write, so which of the two writes
        landed needs no tracking — whatever is on disk is the answer, and it is handed to
        :func:`_unrecorded_state` with the pod the env is left with. A store that has just refused a
        write may refuse the read too; that is not a second failure to swallow but the honest end of
        what this pass can know, and it says so rather than printing a state it did not read."""
        try:
            meta = self._meta.read(env_id)
        except Exception:  # noqa: BLE001 — the failing store cannot even be read back
            return (
                "Its record could not be read back either — the metadata store is refusing reads "
                "as well as writes — so what this environment now reads cannot be determined from "
                f"here. Assume the worst: a pod that is still {reason.still}."
            )
        if meta is None:
            return "Its record is gone from the share, so nothing is left to read it from."
        return _unrecorded_state(meta, pod, reason)
