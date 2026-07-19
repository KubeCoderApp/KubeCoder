"""The env's pod is gone, or dead, and **KubeCoder did not ask for it** (slice 082, D154): an API
eviction, a ``kubectl drain``, a plain ``kubectl delete pod`` — or a node-pressure eviction, which
does not remove the pod at all but leaves it behind as a ``Failed`` **corpse**.

Two incidents, **one decision procedure**: the same gates, the same confirming read and the same
serialised write half decide both, and they differ only in the words they record — the departure
(:func:`departure_error`) or the eviction (:func:`failed_pod_error`). That is deliberate. A
``failed`` verdict is exactly as racy as an ``absent`` one (an operator Retry landing mid-read
replaces the corpse), so a second, unguarded write path for the corpse would have to re-derive every
suppression this one already has, and would get one of them wrong.

Env pods are imperative — nothing recreates one. Before this module, a departed env flickered to
``starting`` (a pod-less bring-up op is a *pending* status, status.py), sat there for the recovery
pass's 300 s grace, and was then handed an error claiming *"the controller restarted
mid-bring-up"* — which was untrue. This detector catches the departure **the moment the pod starts
terminating**, while the pod is still there to prove it existed, and records an **honest** error.
The corpse's failure was the mirror image — *loud but mute*: ``derive_status`` already read its
failed phase as ``error`` and already emitted ``environment.error``, but nothing recorded **why**,
so the operator's error card explained nothing. Now it does.

**The policy: error + notify at once, never auto-re-drive.** The env reaches ``error`` within
seconds and the operator re-drives with the Retry they already have. The notification is the
existing ``environment.error`` event — already the only *loud* Telegram event (D107), so there is
no new EventType, no contract change, no bot change. An API eviction and a manual ``kubectl delete
pod`` are indistinguishable at the watch, so no policy branches on which one it was. **This module
creates no pod and submits no bring-up. Ever.**

**The invariant it rests on** (``recovery.md``, "the pod-alive marker"): the marker means *under
the current op, the controller observed this env's pod alive*, and ``MetadataStore.set_op`` is its
one clearer. So every branch here fires only when the marker is **present** and only after an
authoritative read confirms the pod is **not alive now**. The marker says "it was alive under this
op"; the read says "it is not alive now"; **the difference between those two facts is the
incident** — and nothing else in the system is. That is what makes suppression *structural* rather
than a list of special cases: every commanded pod removal (stop / kill / delete, the compensating
delete after a supersede) records its op **first**, so the marker is already gone by the time the
pod is, and a dying or dead pod is not evidence and cannot re-stamp it (``pod_alive.py``).

**Why a cache observation is never enough.** ``LiveCache`` is lossy by construction (``watch.md``):
``set_pod(env_id, None)`` *pops* the slot, so on a ``DELETED`` the cache always reads pod-absent;
``replace_pods`` swaps the whole map on any relist, and the pods and services threads relist
independently, so a services-thread relist can wipe a live env's pod entry; and the watch thread
handles events serially, so a stale snapshot can be processed long after the world moved on. The
cache is therefore only the **trigger**; one ``get_pod`` — normalised through the same
``live_pod_from_obj`` extraction the watch uses and classified by the same one predicate
(:func:`~kubecoder_controller.pod_alive.pod_now`) — converts *"the cache suggests trouble"* into
*"the cluster confirms it"*, as of the point of decision.

**Gate order is load-bearing**, cheapest and most decisive first (:meth:`DepartureDetector.check`):

1. **the cache** (free) — a healthy running env stops here, on every event, at zero IO cost. The
   mirror image of ``PodAliveObserver.observe``'s gate 1, so at most one of the two proceeds past
   its first gate on any one hook entry.
2. **the record** (one lock-free read: op, error and marker together) — a bring-up op, no error
   recorded (the latch: the error, once written, makes every later event a no-op), and **the marker
   present**. This gate precedes the read, so an env with no marker — an interrupted or
   not-yet-started bring-up: pod-less, error-less, and hit on *every* hook entry — never issues a
   k8s read at all. Without it, every stuck-bring-up env would read the apiserver on every hook
   entry for up to 300 s, to no purpose.
3. **the job slot** — defence-in-depth for the windows that open *outside* ``gate.job`` (the slot is
   acquired on the **worker** thread, so a merely *queued* bring-up holds nothing, unboundedly — no
   suppression argument here may rest on it). It carries the argument in exactly **one** place: the
   ``[delete → recreate]`` window ``create_pod`` opens on a dead same-named pod lies entirely
   *inside* ``gate.job``, so the slot is provably held for its whole length. There the gate is not
   defence-in-depth — it is *the* suppressor, which is why asking ``in_flight`` **once** is not
   enough: that is a point-in-time answer, and the decision is not a point. The **job epoch**
   (``EnvGate.job_epoch``) is captured with it and re-checked at the write, so a bring-up that runs
   *entirely inside* the confirming read cannot slip through the gap between the two ``None``\\ s it
   leaves behind. Keep both; do not weaken them.
4. **the confirming read** (authoritative, rare) — the pod name is deterministic (it *is* the
   env-id), so one read settles the question: **alive** → do not fire (healthy, or freshly
   recreated — this is what neutralises every lossy-cache shape); **terminating** or **absent** →
   record the departure; **failed** → record the eviction, naming the corpse's own reason; a
   failed/timed-out read → do nothing, because the detector never latches on an unknown.

**"Exactly once" is a consequence of the invariant, not of a guard.** The corpse's message fires
once per incident, and the two things that make that true were already here:

- **repeat observations** of the same corpse are no-ops, because the recorded error is the latch
  (gate 2) — which also means the corpse is no longer the one shape whose read cost the latch fails
  to bound: it now costs **one** confirming read, like every other incident. The same gate is what
  makes a later **reap** of that corpse (k8s garbage-collecting it, or the operator deleting it by
  hand) record no *second*, contradictory "your pod went away" error: the eviction message stays the
  message.
- **the operator's Retry** — the common one, against a corpse that was already dead when ``/start``
  ran — is silent for its *whole* length, including the slow half between ``create_service``'s
  replace (which enters this hook, with the corpse still present) and ``create_pod``'s replacement
  of the corpse: ``set_op(start)`` clears the marker, and a failed pod is **never evidence**
  (``pod_alive.py``), so nothing re-stamps it and gate 2 declines every entry. Note what this does
  **not** rest on: the job slot, which a merely *queued* bring-up does not hold.

**The one case it does not cover, stated rather than hidden** (``INVARIANT.md``, "The case this does
not cover"): a bring-up that starts against a **live** pod re-stamps the marker legitimately, so if
*that* pod is evicted mid-bring-up this recorder fires during the operator's own Retry. The error is
honest — a real eviction happened — and the completing bring-up erases it, so the env converges
``running``. **Which clear does that, precisely**: the epoch guard below (``ran_jobs``) declines
this write outright once a bring-up has taken the job slot, so a write that *does* land necessarily
lands while the Retry is still QUEUED — and the Retry then clears the stored issue list at the top
of its own execution (``EnvironmentService._bring_up``). "Mid-bring-up" describes when the
**eviction** happens, not when this module writes. It is not suppressed by letting a failed pod
stamp the marker: that would re-open the Retry re-fire above, which is worse.

**And the gap it cannot cover.** A pod that reaches a failed phase **without ever having been
observed alive under the current op** carries no marker, so gate 2 declines and no explanatory error
is recorded. Two ways in: a pod created and evicted between two observations, and the one-off env
whose corpse already existed when this controller first started. Such an env still derives ``error``
from the phase and still emits exactly one loud ``environment.error`` — no worse than before the
slice — but its card carries no explanation. That is the documented price of the marker
(``recovery.md``); the fix is *not* to let a failed pod count as evidence.

**The write half is serialised, and the verdict is bound to the op *instance* it was decided
from.** The gates above run **outside** the store lock — they must, because gate 4 is a network
round trip and the lock is never held across one (the §6.6 lock-ordering rule). So the record is
mutable for the whole decision, and the watch runs *two* threads that both enter the hook for the
same env while the API thread mutates it. Writing the verdict back on the strength of the gate-2
snapshot alone would be a **check-then-act**, and it would fire on a routine ``/stop``: the
operator's Stop lands mid-read, ``set_op(stop)`` clears the marker and deletes the pod, and the
stale verdict then latches a loud *"your pod was evicted"* error on a healthy, successfully stopped
env.

So ``_check`` captures the op instance (``EnvMetadata.op_instance`` — the op **and** its
``op_set_at`` recording stamp) before it decides, then re-reads and re-validates against it
**inside** ``MetadataStore.locked``, immediately before recording. Re-checking the op's *value*
there is not enough: a Retry landing mid-read clears the marker, recreates the pod and has it
**re-stamped**, so every value gate reads satisfied again — and the verdict, which is about the
*old* pod, would be recorded on an env that is running right now. Two ordering facts make the
suppression airtight: ``set_op`` refreshes ``op_set_at`` on every call, so no two recordings share
an instance; and every commanded removal records its op **before** touching the pod, so a read that
finds the pod gone necessarily ran *after* the op write that must veto it. (The same discipline,
for the same reason, as ``PodAliveObserver._stamp``.)

**The cost, stated.** The read runs on the watch thread, bounded by
``IMPERATIVE_REQUEST_TIMEOUT_SECONDS`` (k8s.py). Worst case — a resync-replay walking every cached
env-id — it is one read per env that has genuinely just lost its pod (marker present, error-free,
cache showing no alive pod), plus the rare lossy-cache blip; the error latch then stops any repeat.
At homelab scale that is a handful of reads, and an apiserver slow enough to matter has already
broken the watch itself, which the crash-only watchdog polices.

**Blast radius.** The composed hook is not a pod-delete hook: it fires for every pod **and service**
event, and from the resync-replay for every cached env-id on each stream reconnect (the routine
300 s server timeout of *both* streams). So the detector runs at moments when no pod event happened
at all — which is exactly what gives a departure lost in a stream gap a second chance. **Port-less
envs** (no Service) are the exception: they drop out of ``LiveCache.env_ids()`` once their pod is
gone, so the replay never revisits them, and for them the recovery pass is the only backstop.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from datetime import UTC, datetime
from functools import partial
from typing import TYPE_CHECKING

from kubecoder_contracts import EnvIssue, IssueSeverity

from .env_gate import JobKind
from .k8s import K8sClient
from .live import LiveCache, PodLiveness, pod_liveness
from .metadata import BRINGUP_OPS, EnvMetadata, MetadataStore
from .pod_alive import pod_snapshot_now

if TYPE_CHECKING:
    from .environment_service import EnvironmentService

logger = logging.getLogger(__name__)

# The two verdicts of the confirming read that are a *departure* — the pod is not there any more.
# ``alive`` is a healthy (or freshly recreated) pod and fires nothing; ``failed`` is a corpse, still
# present, and it is the OTHER incident this module records (:func:`failed_pod_error`).
_DEPARTED = frozenset({PodLiveness.terminating, PodLiveness.absent})

# The pod-level ``status.reason`` k8s writes on a node-pressure eviction — the one token this module
# curates into operator language (below). No raw token is ever dumped into the message: the message
# says what happened, in words (store.py's curation contract).
#
# What this module is handed is NOT the pod's ``status.reason`` — it is whatever
# ``live._restart_reason`` **lifted** into ``LivePod.restart_reason``, and that extraction was
# written (slice 007) to answer *"why did this pod RESTART"*, not *"why did this pod die"*. It reads
# exactly two fields on a container: ``state.waiting.reason`` (only ``CrashLoopBackOff``) and
# ``last_state.terminated`` — the termination of a **previous** instance, i.e. a restart the pod
# SURVIVED. It never reads ``state.terminated``, where the terminal reason of the instance that just
# died lives.
#
# So on a corpse, what actually arrives here is:
#   - ``Evicted`` — the pod-level token, and the only one lifted (node-pressure eviction);
#   - a token from an EARLIER involuntary restart (``OOMKilled``, ``Error``) the pod survived before
#     it died — held, but about a different event;
#   - ``None`` for everything else, INCLUDING the two shapes one would most expect to speak: a
#     graceful node shutdown (pod-level ``Shutdown`` + the container's terminal
#     ``state.terminated: ContainerStatusUnknown``), and an admission reject (``NodeAffinity``,
#     ``UnexpectedAdmissionError``). Both are dropped whole by the extraction.
#
# ``reason is None`` therefore means **this controller is holding no cause**. It does NOT mean the
# cluster reported none — nothing here ever looked at the fields that would say. That gap (the
# recorder cannot see what the pod object carries) is real and stated in recovery.md, not papered
# over; :func:`failed_pod_error` is written to it and claims only what the controller knows.
_EVICTED = "Evicted"


def departure_error(time: datetime) -> EnvIssue:
    """The honest error text — **one** definition, reused wherever a departure is recorded (the
    recovery pass records the same incident when a stream gap swallowed the pod's events).

    It is what the operator actually reads: the detail becomes the env's ``status_reason``
    (store.py) and the body of the bot's error card. So it says what happened — the pod went away
    **without KubeCoder stopping it** — and what to do about it. It claims **no** controller
    restart (there was none) and does **not** suggest the pod was never created (it was: the marker
    proves the controller saw it alive under this very op)."""
    return EnvIssue(
        severity=IssueSeverity.error,
        title="the environment's pod went away",
        detail=(
            "the environment's pod was removed without KubeCoder stopping it — evicted by "
            "Kubernetes (node pressure, a drain) or deleted directly. The environment is down "
            "and will not come back on its own; Start it to bring it back up."
        ),
        time=time,
    )


def failed_pod_error(reason: str | None, time: datetime) -> EnvIssue:
    """The honest error text for the **other** eviction flavour: the pod that stayed behind.

    A node-pressure eviction does not remove the pod object — it leaves it in a ``Failed`` phase
    with ``status.reason=Evicted``. That env was already *loud* (``derive_status`` reads a failed
    phase as ``error``, which emits ``environment.error``) but **mute**: nothing recorded why, so
    the operator's error card explained nothing. This is the explanation, and it is what the
    operator reads — the detail becomes the env's ``status_reason`` (store.py) and the body of the
    bot's error card.

    ``reason`` is the **lifted** ``LivePod.restart_reason`` (see ``_EVICTED`` above — it is *not*
    the pod's raw ``status.reason``), and it is **curated, never dumped**: the detail is prose,
    never a Kubernetes token in a sentence. The token is not lost by that — the bot renders it on
    its own ``Last restart:`` line whenever the pod object is still there (render.py), and task 07
    logs it verbatim — and the detail's job is to say what it *means*.

    Three outcomes, and **every one of them claims only what this controller knows** — which, per
    the note above, is less than the pod object carries. Two claims it therefore never makes:

    - *"the cluster did not say"* — this module reads no pod-level token but ``Evicted`` and no
      terminal container reason at all, so it has not established silence and cannot allege it. That
      is exactly the sentence this function used to ship, printed beneath a card that was showing a
      token one line up.
    - *"an eviction may have done this"* — an eviction **always** carries pod-level ``Evicted``, so
      it always takes the first branch. The other two have thereby established that this death was
      *not* an eviction; neither one offers it as a guess.

    The branches:

    - ``Evicted`` — the node-pressure eviction, the reason this detector exists for. It gets the
      sentence it deserves.
    - **a reason held, but about a different event** — the extraction only ever hands us a token
      from a restart the pod *survived* (``OOMKilled``, ``Error`` in ``last_state.terminated``). It
      is the one the bot is showing on ``Last restart:``, so the message acknowledges it — as a
      restart reason, which is what it is — and says plainly that it names no cause for the death.
    - **no reason held** — the ``None`` above, and the common case: a node reboot, an admission
      reject, anything whose token the extraction drops. The controller has **no cause to name**,
      and that is all the message says.

    All three are non-empty, all three are prose, and all three name a *dead* pod: env pods are
    ``restartPolicy: Always`` and nothing recreates one, so a failed pod is terminally dead and the
    env stays ``error`` until the operator Starts it."""
    if reason == _EVICTED:
        return EnvIssue(
            severity=IssueSeverity.error,
            title="the environment's pod was evicted",
            detail=(
                "Kubernetes evicted the environment's pod — the node it was running on came under "
                "pressure (it ran out of memory or disk). The pod is dead and nothing will restart "
                "it; Start the environment to bring it back up."
            ),
            time=time,
        )
    if reason is not None:
        return EnvIssue(
            severity=IssueSeverity.error,
            title="the environment's pod died",
            detail=(
                "the environment's pod stopped and Kubernetes will not restart it. The only reason "
                "Kubernetes gives for this pod is the one for an earlier restart it survived, "
                "which says nothing about the death itself — so KubeCoder has no cause to name for "
                "it. A node reboot or a node failure are the usual ones. The environment is down "
                "and will not come back on its own; Start it to bring it back up."
            ),
            time=time,
        )
    return EnvIssue(
        severity=IssueSeverity.error,
        title="the environment's pod died",
        detail=(
            "the environment's pod stopped and Kubernetes will not restart it, and KubeCoder has "
            "no cause to name for it — a node reboot or a node failure are the usual ones. The "
            "environment is down and will not come back on its own; Start it to bring it back up."
        ),
        time=time,
    )


def _log_corpse(
    env_id: str, liveness: PodLiveness, alive_at: datetime | None, reason: str | None
) -> None:
    """The corpse's line in the log — **the same three-way split as :func:`failed_pod_error`**, and
    that is the whole point of it: the operator reads the log and the error card side by side, and
    the two may not disagree about what killed the pod (slice 082, task 07).

    The raw token belongs *here* and nowhere else — the card is deliberately curated and never dumps
    a Kubernetes token, while the log is the surface an operator diagnoses from. But **dumping the
    token is not the same as captioning it as the cause of death**, and only one of the three
    branches may do the latter:

    - ``Evicted`` — the pod-level token, lifted unconditionally, and the one reason the extraction
      holds that *is* about this death. It names the cause.
    - **a token held, but about a different event** — ``live._restart_reason`` only ever lifts a
      container reason from ``last_state.terminated``, i.e. a restart the pod **survived**
      (``OOMKilled``, ``Error``). It is logged verbatim, *as what it is*: the pod's last restart
      reason, which says nothing about the death. Presenting it as "the reason Kubernetes gives for
      this death" would send the operator chasing a memory limit for a pod a node reboot killed —
      and would contradict the card, which says in so many words that this token names no cause.
    - **nothing held** — the common real-world corpse (a node reboot, an admission reject): both of
      its tokens are dropped by the extraction (the gap is Triage #211). Say exactly that. Do not
      allege the cluster reported nothing (this module never read the fields that would say), and do
      not guess an eviction — an eviction always carries ``Evicted`` and takes the first branch."""
    if reason == _EVICTED:
        logger.warning(
            "env %s: the pod died in place, uncommanded — Kubernetes evicted it and the corpse is "
            "still there (%s, alive at %s); pod reason: %s; recording the failed-pod error",
            env_id,
            liveness,
            alive_at,
            reason,
        )
    elif reason is not None:
        logger.warning(
            "env %s: the pod died in place, uncommanded — the corpse is still there (%s, alive at "
            "%s) and the controller holds no cause for the death; the only reason it holds for "
            "this pod is %s, and that is for an earlier restart the pod survived; recording the "
            "failed-pod error",
            env_id,
            liveness,
            alive_at,
            reason,
        )
    else:
        logger.warning(
            "env %s: the pod died in place, uncommanded — the corpse is still there (%s, alive at "
            "%s) and the controller holds no reason for it; recording the failed-pod error",
            env_id,
            liveness,
            alive_at,
        )


def _suspect(meta: EnvMetadata) -> bool:
    """The record permits a verdict — either of them: it is under a bring-up op, carries no error
    yet (the latch), and **holds the marker** — the controller observed this env's pod alive under
    this very op, so a pod-less env now is a pod that *went away*, and a corpse now is a pod that
    *died*, rather than one that never existed.

    The no-error gate is **the whole of the idempotence here, and it is load-bearing twice over**:
    one incident → one message (so a corpse's reap records no second, contradictory departure
    error) *and* the safety of ``create_pod``'s give-up — which exits its ``[delete → recreate]``
    window with the env marked and pod-less, and hands off to this gate by recording its error
    while it still holds the job slot (INVARIANT.md, "The pod deletes"). The store below **appends**
    — it has no overwrite to fall back on and never had a dedup — so removing this gate would not
    make a later message replace an earlier one, it would make the env carry both.

    It reads ``has_error`` — an ``error``-severity entry exists — not "the list is non-empty": an
    env carrying only a warning has recorded no failure, and a departure that happens to it is a
    first incident, not a second."""
    return meta.op in BRINGUP_OPS and not meta.has_error and meta.pod_alive_at is not None


class DepartureDetector:
    """Records an honest ``error`` on an env whose pod went away — or died in place — uncommanded.

    Wired into the composed watch change hook, **ahead of the reconciler** in both composition
    roots — which is what makes the transition ``running → error`` in one step instead of ``running
    → starting → error``: the reconcile that follows re-derives the status with the error already
    recorded, and a recorded error wins over the pod (status.py), so the flicker cannot happen even
    while the terminating pod is still present. For the corpse the ordering matters for a second
    reason: the status was *already* ``error`` (off the failed phase), and it is the recorded error
    that turns the operator's card from a bare status into an explanation."""

    def __init__(
        self,
        metadata_store: MetadataStore,
        cache: LiveCache,
        k8s: K8sClient,
        env_service: EnvironmentService,
    ) -> None:
        self._meta = metadata_store
        self._cache = cache
        self._k8s = k8s
        # The read-only in-flight query only (gate 3) — the detector never drives a lifecycle op.
        self._env_service = env_service

    def check(self, env_id: str) -> None:
        """Record the honest error if ``env_id``'s pod is gone, dying, or dead under a bring-up that
        had already seen it alive. A no-op otherwise.

        Never raises: it runs on the watch thread, where one env's failure — a store error, an
        apiserver blip on the confirming read — must not take the caller down. A failed
        confirmation records nothing; the next hook entry retries."""
        # Gate 1 — the cache (free). A healthy running env stops here on every event.
        if pod_liveness(self._cache.get_pod(env_id)) is PodLiveness.alive:
            return
        try:
            self._check(env_id)
        except Exception:  # noqa: BLE001 — one env's check must never break the watch hook
            logger.exception("departure check failed for env %s", env_id)

    def _check(self, env_id: str) -> None:
        # Gate 2 — the record (one lock-free read: op, error and marker together). THE invariant's
        # gate, and it comes BEFORE the read: an unmarked env never reaches the apiserver.
        meta = self._meta.read(env_id)
        if meta is None:
            return  # the env folder raced away under a delete — a no-op, not a crash
        if not _suspect(meta):
            return
        # The op INSTANCE the verdict is about to be gathered under (``EnvMetadata.op_instance``).
        # Carried across the read for the same reason the marker's stamp carries it: the record is
        # mutable for the whole round trip, and the op's *value* is not enough to detect that it
        # moved — a Retry returns it to ``start``.
        observed_under = meta.op_instance
        alive_at = meta.pod_alive_at
        # Gate 3 — the job slot. Defence-in-depth everywhere except create_pod's [delete →
        # recreate] of a dead pod, which runs inside ``gate.job`` and is suppressed by this gate
        # alone. Keep it; do not weaken it — but never rest a suppression argument on it (a merely
        # queued bring-up holds no slot).
        #
        # ``in_flight`` alone is only a *point-in-time* answer, and this decision is not a point —
        # it spans the apiserver read below. So the job EPOCH is captured too and re-checked at the
        # write: a bring-up that starts, deletes the dead pod, recreates it and finishes, all inside
        # our read, would otherwise leave ``in_flight`` reading ``None`` on both sides of its own
        # window, as if it had never run. The epoch is what makes the slot's suppression a fact at
        # the moment of *writing* rather than at the moment of asking.
        #
        # THE ORDER OF THESE TWO READS IS THE MECHANISM, and it must stay this way. ``job()`` bumps
        # the epoch on the worker thread as it acquires the slot, so a bring-up that acquires
        # *between* the two reads would bump the epoch BEFORE a later baseline read — folding its
        # own bump into the baseline, and so making itself invisible to the write half, which then
        # sees an epoch that "never moved". Baseline first, and the two reads are exhaustive:
        #   - a job holding the slot BEFORE the baseline and still holding it → ``in_flight``
        #     reports it here, and we return;
        #   - a job that acquires the slot AT OR AFTER the baseline → its bump lands above the
        #     baseline, so the write half sees the epoch move and declines — whether it is still
        #     running by then or has already come and gone.
        # (So the write half need not re-ask ``in_flight``: a job running at write time either was
        # running here — and we returned — or started after the baseline and moved the epoch.)
        ran_jobs = self._env_service.job_epoch(env_id)
        if self._env_service.job_in_flight(env_id) is JobKind.bringup:
            return
        # Gate 4 — the confirming read (authoritative, rare). The cache is lossy; only the
        # apiserver can say whether the pod is alive *now*. Taken deliberately OUTSIDE the store
        # lock (the lock is held across the store's own file IO and nothing else — the §6.6
        # lock-ordering rule), which is exactly why the write half below has to re-validate.
        #
        # ONE read, ONE predicate, TWO incidents — and the same gates decided both, which is what
        # makes them equally suppressible. ``failed`` is a corpse: still present (so it did not
        # depart), terminally dead (env pods are restartPolicy: Always), and the reason it carries
        # is the message. ``alive`` fires nothing — it is what neutralises every lossy-cache shape,
        # including a stale ``Failed`` snapshot handled after a Retry already replaced the corpse.
        # READ #2 (slice 082) — the single most valuable line in an eviction incident: this read
        # decides whether a durable, LOUD error is latched on an env. Its four outcomes are logged
        # HERE, at the call site, and not inside ``pod_snapshot_now`` — the marker's stamp takes the
        # very same read for the opposite reason (may I write durable evidence?), and one line at
        # the shared seam could not tell an operator which branch of this slice was even running.
        pod = pod_snapshot_now(self._k8s, env_id)
        liveness = pod_liveness(pod)
        if liveness is PodLiveness.failed:
            # A corpse is present by definition (``pod_liveness`` classifies ``None`` as absent), so
            # its own reason is in hand — no second read against a world that has moved on.
            record: Callable[[datetime], EnvIssue] = partial(
                failed_pod_error, pod.restart_reason
            )
        elif liveness in _DEPARTED:
            record = departure_error
        else:
            # "I checked, and the pod is fine" — the line an operator chasing a phantom eviction
            # needs, and the one outcome of this read that used to be silent.
            logger.info(
                "env %s: confirming read says the pod is %s — nothing departed (alive at %s)",
                env_id,
                liveness,
                alive_at,
            )
            return

        # The write half, as ONE unit against the record: re-read inside the store's per-env lock
        # and record only if the record is STILL the one this verdict is about — same op instance,
        # still marked, still error-free. Everything between gate 2 and here ran unsynchronised, and
        # the gap contains a *network round trip*: the API thread can Stop/Kill/Delete the env, and
        # the operator can Retry it, at any instant inside it.
        #
        # This is what makes the suppression hold ACROSS THREADS rather than merely in event order.
        # Both racing shapes are closed by the same check, and neither is closed without it:
        #   - a commanded removal (stop/kill/delete) records its op FIRST and only then touches the
        #     pod — so a read that finds the pod gone necessarily ran after ``set_op`` landed, and
        #     the re-read sees the new op (and the cleared marker). Without this, a routine Stop
        #     latches a durable "your pod was evicted" error on a healthy, successfully stopped env.
        #   - a Retry that lands mid-read clears the marker, recreates the pod and has it re-stamped
        #     — so every *value* gate is satisfied again and a value-only re-check would happily
        #     record a departure on an env that is running RIGHT NOW. The op instance is what
        #     declines it: this verdict is about the OLD pod, under the OLD bring-up.
        #   - a bring-up that RUNS under the read — the one case where the op instance does NOT move
        #     (a re-drive against a still-alive pod legitimately re-stamps the marker under the same
        #     op, INVARIANT.md §"The case this does not cover") and where create_pod's [delete →
        #     recreate] of a dead pod makes the read's "absent" a lie by the time it lands. The
        #     job epoch declines it. Nothing else here can: the record is untouched, so every
        #     record gate still reads exactly as it did.
        # A ``set_op`` that lands after this write is serialised behind the lock; the error it
        # finds is the operator's to clear (and a bring-up clears the whole stored issue list at
        # the top of its execution — which is what erases an entry this module wrote, since the
        # epoch guard above confines every write it makes to the window BEFORE that bring-up takes
        # the slot).
        #
        # The gate query under the store lock is safe by construction: the gate's short lock is a
        # LEAF (env_gate.py holds it across nothing at all), so store → gate cannot cycle. The §6.6
        # ban is on the other direction — never a store write, a reconcile or any k8s/IO under the
        # GATE's lock — and it is untouched here.
        with self._meta.locked(env_id):
            meta = self._meta.read(env_id)
            if meta is None:
                return
            if (
                not _suspect(meta)
                or meta.op_instance != observed_under
                or self._env_service.job_epoch(env_id) != ran_jobs
            ):
                logger.info(
                    "env %s: departure verdict (%s) declined — the world moved under it "
                    "(op=%s, marker=%s, error=%s, jobs=%s→%s)",
                    env_id,
                    liveness,
                    meta.op,
                    meta.pod_alive_at,
                    meta.has_error,
                    ran_jobs,
                    self._env_service.job_epoch(env_id),
                )
                return
            # ``append_issue`` takes the env lock itself; it is re-entrant, so it writes straight
            # through the one we are holding — the check and the write are one indivisible unit.
            self._meta.append_issue(env_id, record(datetime.now(UTC)))
        # The reconcile that follows in the composed hook then derives ``error`` (a recorded error
        # wins over the pod — so this holds even while the terminating pod, or the corpse, is still
        # present) and emits ``environment.error``, which IS the notification.
        #
        # TWO incidents, TWO lines — the same split the two curated error texts make one layer up
        # (``failed_pod_error`` vs ``departure_error``). One line carrying a liveness field for both
        # would leave the log contradicting the error card the operator is reading beside it: a
        # corpse is *still there* and a departed pod is *gone*, and only one of them ever names a
        # cause.
        if liveness is PodLiveness.failed:
            _log_corpse(env_id, liveness, alive_at, pod.restart_reason)
        else:
            logger.warning(
                "env %s: the pod went away, uncommanded (%s, alive at %s); recording the departure "
                "error",
                env_id,
                liveness,
                alive_at,
            )
