"""The boot upgrade roll — restart every env left behind by the previous deployment (slice 083,
D156).

Deploying a new KubeCoder version **restarts all running environments**. That is a hard rule, not a
best effort: the controller↔worker surface has **no backwards compatibility** by policy (clean
breaking changes on internal interfaces), so an env pod running a stale worker against a newer
controller is a **broken** env, not a working one. Everything the worker ships — including the
embedded env ``CLAUDE.md`` template — propagates by the same pod recreate, which is why template
propagation needs no mechanism of its own.

The whole feature is: **at boot, compare and roll.** The chart stamps the controller's pod template
with a ``deployment`` annotation that changes on every helm render; the Downward API hands it to the
controller as its own id (``Settings.deployment_id``, ``config._resolve_deployment_id``); the
composer stamps that id on every env pod it composes (``DEPLOYMENT_ID_ANNOTATION``); and this pass —
run once at boot, after the watch has warmed the cache — restarts every env whose **live pod**
carries a different id. A **missing** stamp counts as stale (a pod composed before the slice, or by
a controller that had no id), so the first deploy after the slice rolls everything once.

**The roll goes through the normal ``stop`` → ``start`` op path** — the same pod-recreate the
full-sync restart already uses (``sync_service.py``), never a raw pod delete. That is not a
convenience, it is D154's pod-delete rule (``lifecycle/recovery.md``, "The pod deletes"), which
names this slice: ``stop()`` records ``op=stop`` **before** it deletes the pod, and ``set_op`` is
the pod-alive marker's one clearer — so by the time the pod goes away the env holds no evidence, and
the departure detector reads a rolled pod as a **commanded** departure rather than an eviction.
Every pod removal this module performs (including the force-Kill escalation below) preserves that
property, because every one of them goes through ``EnvironmentService``, and every op there records
itself first.

**Invariant-first when a roll cannot complete** (the operator's decision, ``qa_log.md`` Q5). The
roll is tear-down-first — ``stop()`` has destroyed the pod by the time ``start()`` runs — so a
failure between the two steps must leave the env neither *quietly running a stale worker* nor
*quietly down*:

- a **failed graceful delete escalates to the force-Kill path** (``EnvironmentService.kill`` —
  D111's zero-grace escape hatch, which exists for exactly this wedge) rather than wedging the env
  in ``stopping`` with the stale worker alive, a state the automatic recovery pass deliberately
  never re-drives (``recovery.py``);
- **any env the roll leaves not-running is left under a bring-up op with a recorded error**, so it
  derives ``error`` and fires the existing loud ``environment.error`` event.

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
stale worker. Visibility is otherwise **logging plus the lifecycle events the ``stop``/``start`` ops
already emit**: no new notification surface, no new event type, no wire-contract change
(``qa_log.md`` Q3).

That guarantee is bought with a **recorded** error, so it holds while the metadata store is
writable — a store that cannot be written records nothing, for this pass or any other. What each
kind of failed write leaves behind (``starting``, ``stopped``/``stopping``, or, on a triple fault,
a live stale ``running``) is spelled out on ``_record_failure``, together with the one loud line
that is the whole of what the roll can still do about it.

**The one env the pass may leave stale — and it is loud too.** Gate 3 skips an env that already has
an async job in flight (the roll never fights a live job, and never re-drives an env converging
down). If that env's pod is *stale*, the pass returns with it still running the previous
deployment's worker: the invariant's single, named exception. It is not silent — the skip logs at
**warning**, per env, and is counted apart from the benign skips. One source can put an env there:
the pass runs behind the socket bind, so a mutating surface-① op can take an env's job slot before
the walk reaches it. The boot recovery kick's delete-resume teardown cannot — its envs carry
``op=delete``, which gate 2 declines a gate earlier.

**Idempotent by construction.** After a roll the env's new pod carries the current id, so a second
boot on the same deployment rolls nothing; a controller OOM / crash-loop / in-place container
restart keeps the **same** pod and therefore the **same** id, so it too rolls nothing — which is the
whole reason the trigger is an id compare and not an unconditional roll on every controller start
(Q1).
"""

from __future__ import annotations

import logging
from collections import Counter
from datetime import UTC, datetime
from enum import StrEnum
from typing import TYPE_CHECKING

from kubecoder_contracts import EnvIssue, IssueSeverity

from .events import EventReconciler
from .live import LiveCache, LivePod, PodLiveness, pod_liveness
from .metadata import (
    BRINGUP_OPS,
    METADATA_FILENAME,
    QUARANTINE_FILENAME,
    EnvMetadata,
    EnvOp,
    MetadataStore,
)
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
    failed = "failed"
    not_running = "not-running"  # gate 1: no pod, a terminating pod, or a failed corpse
    converging_down = "converging-down"  # gate 2: op=stop / op=delete — never re-driven
    # Gate 3 splits in two, because the env behind it has a LIVE pod and the pass never got as far
    # as comparing its stamp: a skipped env whose pod is already current loses nothing, while a
    # skipped env whose pod is STALE is the invariant's one exception — the pass returns leaving it
    # on the previous deployment's worker. The two must never share a bucket.
    job_in_flight = "job-in-flight"  # gate 3, pod already current: a benign skip
    stale_job_in_flight = "left-stale"  # gate 3, pod STALE: skipped, still stale — and warned about
    current = "already-current"  # gate 4: the pod already carries this deployment's id
    # Gate 5: the record is the poison-record repair's stand-in (slice 063). Like the gate-3 stale
    # skip this leaves a stale worker running, so it never shares a bucket with the benign skips.
    quarantined = "record-corrupt"


# How much of the failure's own text an operator-facing message carries. The cause is embedded
# *ahead of* the instruction that follows it ("Kill the environment and then Start it"), so no
# exception may push that instruction out of view: long enough for a sentence, short enough to stay
# one.
CAUSE_CAP = 160


def _cause(exc: BaseException) -> str:
    """The failure as **one short, readable line** for an operator-facing message.

    The recorded detail becomes the env's ``status_reason`` and the body of the bot's error card,
    and the instruction the operator must act on sits *behind* this text — so it has to stay one
    readable sentence's worth, whatever was raised.

    A ``ProblemException`` already is one: it stringifies to its title (*"node srvk8s4 is at its
    environment limit"*). A ``kubernetes`` ``ApiException`` — what ``stop()`` / ``kill()`` raise out
    of a failed pod delete, i.e. the case this function exists to serve — is **not**: its
    ``__str__`` is a transport dump (``(500)`` / ``Reason: …`` / ``HTTP response headers:
    HTTPHeaderDict({…})`` / ``HTTP response body: {…}`` — ``kubernetes/client/rest.py``), and merely
    collapsing its newlines would put a wall of HTTP headers in front of the actionable half of the
    error card. It is therefore reduced to the two parts that identify the failure — **status and
    reason** — and everything else is collapsed to one line. Both are then capped at
    :data:`CAUSE_CAP`."""
    # The kubernetes client is otherwise confined to ``k8s.py``, which imports this exception type
    # at its use sites the same way.
    from kubernetes.client.rest import ApiException

    if isinstance(exc, ApiException):
        reason = " ".join(str(exc.reason).split()) if exc.reason else ""
        text = f"the Kubernetes API answered {exc.status} {reason}".strip()
    else:
        text = " ".join(str(exc).split())
    if len(text) > CAUSE_CAP:
        text = text[:CAUSE_CAP].rstrip() + "…"
    return text


def _start_refused_error(cause: str, time: datetime) -> EnvIssue:
    """The env's pod is **gone** and it could not be started again — most plausibly the admission
    409, since the deploy that lowers ``maxEnvironments`` is exactly the deploy that fires the roll.

    Without this record the env would sit at ``op=stop`` with no pod and derive a silent
    ``stopped``: a running env taken down and left down, indistinguishable from an operator
    ``/stop`` and carrying no notification at all. That is the end-state Q5 forbids."""
    return EnvIssue(
        severity=IssueSeverity.error,
        title="the environment could not be restarted for the new KubeCoder version",
        detail=(
            "a new version of KubeCoder was deployed, so this environment was being restarted onto "
            "the new worker: its pod was removed, but it could not be started again — "
            f"{cause}. The environment is down and will not come back on its own; Start it once "
            "the cause is cleared."
        ),
        time=time,
    )


def _undeletable_pod_error(cause: str, time: datetime) -> EnvIssue:
    """The pod could not be deleted — not gracefully, and not by the force-Kill escalation either —
    so it **may still be running the old worker** against the new controller.

    The action is the one thing the operator cannot guess: a plain Retry/Start is a **no-op**
    against a live same-named pod (``create_pod`` leaves it in place, ``k8s.py``), so only **Kill +
    Start** replaces it. The message says so."""
    return EnvIssue(
        severity=IssueSeverity.error,
        title="the environment could not be restarted for the new KubeCoder version",
        detail=(
            "a new version of KubeCoder was deployed, so this environment was being restarted onto "
            "the new worker — but its pod could not be deleted, not even by a force delete "
            f"({cause}), so it may still be running the old worker against the new controller. "
            "Kill the environment and then Start it: a plain Start cannot replace a pod that is "
            "still there."
        ),
        time=time,
    )


def _unrecorded_state(meta: EnvMetadata, pod: LivePod | None) -> str:
    """What an env whose failure could **not** be recorded is actually left reading — the half of
    the loud line the operator acts on, so it must name the status they will really see.

    **Nothing here is inferred from what the roll tried to do.** ``meta`` is the env's record *read
    back off the share after the failed write*, and the status is then derived from it through the
    one pure function every other reader of an env answers from — the same three arguments
    ``store.py`` passes when it projects an ``Environment`` for the API and the bot::

        derive_status(meta.op, pod, errored=meta.has_error)

    ``has_error`` is the tree's one *"this env has recorded a failure"* predicate (``metadata.py``):
    an ``error``-severity entry in the stored issue list, never merely a non-empty list — a warning
    is not a failure and must not derive ``error`` here any more than it does in ``store.py``.

    Every earlier version of this line reconstructed the state from a subset of those arguments and
    was wrong about some cell of it: the op it *meant* to write rather than the one on disk, a pod
    assumed Ready, an ``errored=False`` that ignored an error the env **arrived** with (CT-10 — an
    env in ``error`` with a live stale pod is an input the roll rolls, and it is exactly what a
    previous roll's un-deletable-pod failure leaves behind; nothing on the roll's path clears it —
    ``stop`` does not touch the stored issues, ``kill`` explicitly never clears them, and ``start``
    raises admission *before* its ``clear_issues``). Read the record, do not model it.

    The pod is classified through :func:`pod_liveness`, the tree's one alive/terminating/failed
    predicate (``live.py``) — a delete that reached the API server and *then* failed the client
    leaves a **terminating** pod, which is on its way out and must not be reported as a stale worker
    still serving traffic.

    Who, if anyone, will clean this up is read off the same record and the same predicate: recovery
    flags an env only when it is **pod-less, under a bring-up op, and carries no error**
    (``recovery._is_stuck``). Two consequences the line must get right, because they pull in
    opposite directions: an env still holding an **older** error is one *nothing* in the system will
    ever revisit (saying "recovery will flag it" of it is the false promise this function exists to
    stop making) — while an env whose pod is merely **terminating** *does* self-heal, because that
    pod finishes going and the env then satisfies recovery's predicate exactly like a pod-less one.
    So the question is not "is there a pod right now" but **"where is this env settling"**; a corpse
    settles nowhere (it stays in the cluster, and recovery never looks at an env that has a pod)."""
    status = derive_status(meta.op, pod, errored=meta.has_error)
    liveness = pod_liveness(pod)
    if liveness is PodLiveness.alive:
        where = (
            "with the previous deployment's pod STILL UP — neither the graceful delete nor the "
            "force-Kill removed it — so this environment is still serving the PREVIOUS "
            "deployment's worker"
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
    # Recovery's own predicate, and the whole of it (``recovery._is_stuck``): **no live pod, a
    # bring-up op, no recorded error**, past the grace window. A pod that is TERMINATING satisfies
    # the first clause as soon as it finishes going — which is the state the sentence above just
    # promised — so it is rescued exactly like a pod-less env, only later. A corpse is not: it stays
    # in the cluster, so the cache keeps showing a pod and recovery never looks. Gating this on
    # ``pod is None`` (rather than on where the pod is HEADED) is what let the line promise
    # self-healing in one breath and deny it in the next.
    settles_pod_less = liveness in {PodLiveness.absent, PodLiveness.terminating}
    if settles_pod_less and meta.op in BRINGUP_OPS and not meta.has_error:
        when = (
            "once its pod has finished going away and the grace window elapses"
            if pod is not None
            else "once the grace window elapses"
        )
        rescue = (
            f"The recovery pass will flag it with its own generic no-pod error {when}: a pod-less "
            "bring-up env carrying no recorded error is precisely what it looks for. So this one "
            "does heal — in recovery's words rather than the roll's."
        )
    else:
        rescue = (
            "NOTHING in the system will revisit it — recovery only ever touches an env that "
            "settles POD-LESS, under a bring-up op AND carrying no error. Nothing but you will "
            "bring it back."
        )
    return f"It reads `{status}` {where}.{stale_error} {rescue}"


class UpgradeRollService:
    """The one-shot boot pass: restart every env whose live pod carries an older (or absent)
    deployment stamp.

    Wired into the app lifespan **after the watch has warmed the cache** (mandatory — the pass reads
    pod state from the live cache, and an unwarmed cache shows every env pod-less, so the pass would
    silently roll **nothing**) and **after the one-shot recovery kick** (so recovery judges "stuck"
    against the pre-roll world; the two act on disjoint sets either way, since a teardown recovery
    resumes runs on an ``op=delete`` env and gate 2 declines it). It is the lifespan's one
    **background** pass: O(fleet) work runs behind uvicorn's socket bind, so the controller answers
    probes while it rolls, and the subscriber set converges through ``on_env_changed``. See
    ``architecture/wiring.md``.

    It returns as soon as the ops are issued: ``start()`` submits the bring-up on the existing
    executor, and that bring-up rides the pod's termination grace exactly as the full-sync restart
    does (``create_pod``'s being-deleted 409 → ``wait_for_pod_gone`` → recreate). The pass does not
    wait for the envs to come back."""

    def __init__(
        self,
        metadata_store: MetadataStore,
        cache: LiveCache,
        events: EventReconciler,
        env_service: EnvironmentService,
        *,
        deployment_id: str,
    ) -> None:
        self._meta = metadata_store
        self._cache = cache
        self._events = events
        # The roll drives the NORMAL ops (stop / kill / start) — it never touches a pod directly,
        # and there is no second restart primitive (CT-08). It also reads the gate's in-flight
        # query (gate 3).
        self._env_service = env_service
        # This controller's own identity (``Settings.deployment_id``): opaque, compared never
        # parsed, and never empty (a missing/blank env var degrades to a fresh per-process id, i.e.
        # to "roll every env on every start" — wasteful, but never stale).
        self._deployment_id = deployment_id

    def roll(self) -> None:
        """Walk every env folder on the share; restart each one running a pod this deployment did
        not compose.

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
                logger.exception("upgrade roll failed for env %s; the pass moves on", env_id)
                outcomes[_Outcome.failed] += 1
        # The stale-and-skipped envs (gate 3 on a stale pod, gate 5 on a repaired record) are
        # deliberately NOT in this total: a skip that leaves a stale worker running is the
        # invariant's exception and gets its own term on the line, so it can never be absorbed into
        # the benign `already-current` count.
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
            stale_term + quarantined_term,
        )

    def _roll_one(self, env_id: str) -> _Outcome:
        """**The predicate** (CT-09) — an env is rolled iff **all five** gates hold. They are stated
        here, once, and each one is an acceptance criterion rather than an implementation detail."""
        # Gate 1 — its pod is ALIVE: present, not terminating, not a failed corpse. Read off the
        # warmed live cache through 082's single alive/terminating/failed predicate (``live.py``),
        # never a second hand-rolled one. So: a **stopped** env has no pod and is not rolled; an env
        # whose bring-up died with the previous controller process has no pod either (there is
        # nothing stale to roll — the next pod created for it carries the current id, and it belongs
        # to recovery); a **terminating** pod is already going; and a **failed** corpse runs no
        # worker at all (082's Retry / recovery paths replace it, composed under the current id).
        pod = self._cache.get_pod(env_id)
        if pod is None or pod_liveness(pod) is not PodLiveness.alive:
            return _Outcome.not_running
        meta = self._meta.read(env_id)
        if meta is None:
            return _Outcome.not_running  # the folder raced away under a delete
        # Gate 2 — its recorded op is a BRING-UP op (create | start). This is what excludes every
        # env **converging down** — ``op=stop`` (stopping) and ``op=delete`` (being torn down) — and
        # an env converging down is NEVER re-driven: a roll that "restarted" it would fight the very
        # teardown it is under. Same set as the recovery pass's (``BRINGUP_OPS``), one definition.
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
        # Gate 3 — no async job is in flight for it. One source reaches it: the pass runs behind the
        # socket bind, so any mutating surface-① op the operator issues against an env the walk has
        # not reached yet still holds that env's job slot when the walk arrives. A teardown the boot
        # recovery kick resumed does NOT — ``resume_delete`` submits only for an env recorded
        # ``op=delete``, which gate 2 declines a gate earlier. It sits BEFORE the stamp compare and
        # stays there: whatever the stamp says, an env with a live job is not rolled. The stamp only
        # decides which of the two skips this is — benign, or the invariant's loud exception.
        if self._env_service.job_in_flight(env_id) is not None:
            return self._skip_in_flight(env_id, pod.deployment_id)
        # Gate 4 — its pod's stamped deployment id differs from this controller's own. A MISSING
        # stamp counts as stale (a pre-slice pod, or one composed by a controller that had no id):
        # it is rolled, and the log says "unstamped" rather than printing an empty old id. The stamp
        # is read off the cache (``LivePod.deployment_id``) — the pass needs no k8s read and parses
        # no annotation of its own.
        if pod.deployment_id == self._deployment_id:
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
            return self._skip_quarantined(env_id, pod.deployment_id)
        return self._restart(env_id, pod.deployment_id)

    def _skip_quarantined(self, env_id: str, stamp: str | None) -> _Outcome:
        """Gate 5 declined the env — and, like the gate-3 stale skip, that leaves a live pod running
        the previous deployment's worker. The operator has to be told, at **warning**, naming the
        env, its stamp and what to do: the roll cannot repair a record, and re-driving the env off
        the stand-in would destroy the running pod for a bring-up that has no real repo to clone."""
        logger.warning(
            "env %s: NOT rolled — its %s was corrupt and this record is the repair's stand-in, not "
            "the environment's own, so the roll will not tear its pod down and re-drive it off "
            "invented identity. Its pod was composed by %s and this controller is %s: this "
            "environment is still running a worker from the previous KubeCoder deployment. Repair "
            "%s on the share (the corrupt bytes are kept beside it as %s) and Start it, or delete "
            "the environment",
            env_id,
            METADATA_FILENAME,
            stamp if stamp else UNSTAMPED,
            self._deployment_id,
            METADATA_FILENAME,
            QUARANTINE_FILENAME,
        )
        return _Outcome.quarantined

    def _skip_in_flight(self, env_id: str, stamp: str | None) -> _Outcome:
        """Gate 3 declined the env — and *which* skip that is depends on the stamp the gate never
        got to compare.

        A pod that already carries this deployment's id would not have been rolled anyway: nothing
        is lost, and the skip stays **quiet**. A **stale** pod is the roll's one exception to its
        own invariant: the pass returns and that env is still running the previous deployment's
        worker, against a controller that has no backwards compatibility with it. Nothing else will
        replace that pod on its own, so the operator has to be told — at **warning**, naming the
        env, its stamp and the consequence."""
        if stamp == self._deployment_id:
            return _Outcome.job_in_flight
        logger.warning(
            "env %s: NOT rolled — an async job was already in flight for it and the upgrade roll "
            "never fights a live job. Its pod was composed by %s and this controller is %s: this "
            "environment is still running a worker from the previous KubeCoder deployment and the "
            "roll did not replace it. Stop it and then Start it once the job has finished (a bare "
            "Start cannot replace a pod that is still there)",
            env_id,
            stamp if stamp else UNSTAMPED,
            self._deployment_id,
        )
        return _Outcome.stale_job_in_flight

    def _restart(self, env_id: str, stamp: str | None) -> _Outcome:
        """``stop()`` → ``start()``: the same pod-recreate path the full-sync restart already uses.
        NOT a raw pod delete, and not a second restart primitive (CT-08)."""
        logger.info(
            "env %s: rolling for a new deployment — its pod was composed by %s, this controller is "
            "%s",
            env_id,
            stamp if stamp else UNSTAMPED,
            self._deployment_id,
        )
        if not self._tear_down(env_id):
            return _Outcome.failed
        try:
            # The bring-up is submitted, not awaited: it runs on the existing executor and rides the
            # old pod's termination grace (``create_pod``'s being-deleted 409 →
            # ``wait_for_pod_gone`` → recreate). A pod wedged Terminating past that cap re-raises
            # the 409 there, and ``_bring_up`` records an error under ``op=start`` — the same
            # end-state as below, through the existing path.
            self._env_service.start(env_id)
        except Exception as exc:  # noqa: BLE001 — a refused restart is RECORDED, never swallowed
            cause = _cause(exc)
            logger.warning(
                "env %s: the upgrade roll removed the pod but the restart was refused (%s); "
                "recording the error — the env must read `error`, never a silent `stopped`",
                env_id,
                cause,
            )
            # ``pod=None``: ``stop()`` succeeded, so the pod the env is left with is *no pod*. Not
            # read back off the cache — the DELETED event may not have landed yet, and deriving from
            # a pod that is already on its way out would name a state that no longer exists.
            self._record_failure(env_id, _start_refused_error(cause, datetime.now(UTC)), pod=None)
            return _Outcome.failed
        return _Outcome.rolled

    def _tear_down(self, env_id: str) -> bool:
        """Take the stale pod down: ``stop()``, escalating to the force-Kill path if its graceful
        delete fails. Returns whether the roll may continue to ``start()``.

        Both ops record ``op=stop`` **before** they touch the pod, so both are **commanded**
        departures — the escalation preserves D154's rule exactly as the plain stop does. Without
        the escalation a failed delete would leave the env wedged in ``stopping`` **with the stale
        worker still running** (recovery deliberately never re-drives a stuck stop; only the
        operator's Kill clears it) — the precise state this slice exists to eliminate."""
        try:
            self._env_service.stop(env_id)
            return True
        except Exception as exc:  # noqa: BLE001 — a wedged delete escalates; it never wedges the env
            logger.warning(
                "env %s: the upgrade roll's graceful pod delete failed (%s); escalating to the "
                "force-Kill path",
                env_id,
                _cause(exc),
            )
        try:
            self._env_service.kill(env_id)
        except Exception as exc:  # noqa: BLE001 — the pod may still be alive and stale → RECORD it
            cause = _cause(exc)
            logger.exception(
                "env %s: the upgrade roll's force-Kill escalation also failed; the pod may still "
                "be running the old worker — recording the error",
                env_id,
            )
            # The pod BOTH deletes failed to remove, as the watch last saw it — so an unrecorded
            # failure names the status this env really derives (a live stale pod that is Ready reads
            # `running`; one that is not reads `starting`; under a surviving `op=stop`, `stopping`).
            # Re-read rather than reused from gate 1: if the delete in fact landed and only the
            # response failed, the cache says so and the message must not claim a pod that is gone.
            self._record_failure(
                env_id,
                _undeletable_pod_error(cause, datetime.now(UTC)),
                pod=self._cache.get_pod(env_id),
            )
            return False
        logger.info(
            "env %s: the force-Kill escalation cleared the stale pod; continuing the roll", env_id
        )
        return True

    def _record_failure(self, env_id: str, error: EnvIssue, *, pod: LivePod | None) -> None:
        """Leave the env under a **bring-up op** with the error recorded, then reconcile — so status
        derives ``error`` and the reconciler emits the existing loud ``environment.error``.

        ``pod`` is the pod the env is **left with**, which only the caller knows: ``None`` from
        ``_restart`` (``stop()`` took it down), and the live one from ``_tear_down`` (neither delete
        could). It is used only to name the state the env really ends in when the record itself
        fails — a claim the loud line must not have to guess at.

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
          on counting against admission until the **recovery pass** picks it up: a pod-less bring-up
          env past ``GRACE`` with no recorded error is flagged there with recovery's own *generic*
          no-pod error (``recovery.py``), so it does land in ``error`` with the loud event — minutes
          late, and in recovery's words rather than this module's. Pod still **alive** (the
          un-deletable-pod leg): the env derives ``running`` if that stale pod is Ready and
          ``starting`` if it is not — either way a quiet, live stale worker, the thing this module
          exists to prevent. It takes a triple fault to get there (graceful delete failed,
          force-Kill failed, store write failed), nothing else will catch it, and the log below is
          the only thing that says so.
        - **``set_op`` did not land** → ``op=stop`` with no error → ``stopped`` (pod gone) or
          ``stopping`` (pod alive), and neither is ever revisited — recovery deliberately never
          re-drives a stuck stop.

        (And an env that arrived **already carrying an error** — CT-10's live-stale-pod-in-
        ``error``, which the roll rolls — keeps it through all of this: ``stop`` does not touch the
        stored issues, ``kill`` explicitly never clears them, and ``start`` raises admission
        *before* its ``clear_issues``. So "no error" is never a safe assumption about the wreckage
        either — and the store **appends**, so this failure joins the older entry rather than
        replacing it; ``status_reason`` then shows this one, the newest.)

        Which is why the **op is written first**: a landed ``op=start`` is the only thing that lets
        the recovery backstop rescue the common (pod-gone, error-free) leg at all, where an env left
        at ``op=stop`` would be inert and unlooked-at forever. What no ordering can buy is a
        *recorded* error — a metadata store that cannot be written can hold no posture at all
        (``EnvironmentService._record_error`` guards exactly the same way, and this module does not
        invent a retry or a rollback for a failing store). So the one thing this leg must never be
        is **quiet** — and the loud line does not *narrate* the table above, it **reads the record
        back** and derives the state from it (:meth:`_left_reading` → :func:`_unrecorded_state`).
        The table says what each failed write leaves; the line says what this env, right now,
        actually reads. Telling an operator "it reads ``starting``, recovery will flag it" about an
        env that really reads ``stopped`` — or ``error`` — and that nothing will ever revisit is
        worse than saying nothing.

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
                "env %s: the upgrade roll failed for this environment AND the failure could not be "
                "recorded on it — the metadata store write did not land, so the environment is "
                "UNRECORDED: this failure is on no card and fires no notification. %s Once the "
                "metadata store is healthy, Kill it and then Start it",
                env_id,
                self._left_reading(env_id, pod),
            )
            return
        self._events.reconcile(env_id)

    def _left_reading(self, env_id: str, pod: LivePod | None) -> str:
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
                "here. Assume the worst: a pod that may still be running the PREVIOUS deployment's "
                "worker."
            )
        if meta is None:
            return "Its record is gone from the share, so nothing is left to read it from."
        return _unrecorded_state(meta, pod)
