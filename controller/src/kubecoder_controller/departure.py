"""The env's pod is gone, or dead, and **KubeCoder did not ask for it** (slice 082, D154): a plain
``kubectl delete pod``, or a node-pressure eviction, which does not remove the pod at all but leaves
it behind as a ``Failed`` **corpse** — or the Eviction API a ``kubectl drain`` calls, which
KubeCoder did not ask for but Kubernetes *did*, and which is the one departure here that records
nothing at all (slice 217).

Two incidents, **one decision procedure**: the same gates, the same confirming read and the same
serialised write half decide both, and they differ only in the words they record — the departure
(:func:`departure_error`) or the eviction (:func:`failed_pod_error`). That is deliberate. A
``failed`` verdict is exactly as racy as an ``absent`` one (an operator Retry landing mid-read
replaces the corpse), so a second, unguarded write path for the corpse would have to re-derive every
suppression this one already has, and would get one of them wrong.

Env pods are imperative — nothing recreates one. Before this module, a departed env flickered to
``starting`` (a pod-less bring-up op is a *pending* status, status.py), sat there for the stuck-env
pass's 300 s grace, and was then handed an error claiming *"the controller restarted
mid-bring-up"* — which was untrue. This detector catches the departure **the moment the pod starts
terminating**, while the pod is still there to prove it existed, and records an **honest** error.
The corpse's failure was the mirror image — *loud but mute*: ``derive_status`` already read its
failed phase as ``error`` — an arrival the bot alerts on, loudly — but nothing recorded
**why**, so the operator's card and alert explained nothing. Now it does.

**The policy for an UNPLANNED departure: error + notify at once, never auto-re-drive.** The env
reaches ``error`` within seconds and the operator re-drives with the Retry they already have. The
notification is the env's own arrival at ``error`` — an arrival the bot already alerts on, loud like
every alert (D107), so it needs nothing on the wire and nothing in the bot of its own.

**The one departure that is planned** (slice 217, overruling D154's *"no policy here branches on
which one it was"*): the pod carries Kubernetes' own deliberate-disruption condition
``DisruptionTarget`` with the reason ``EvictionByEvictionAPI`` — the Eviction API a ``kubectl
drain`` goes through, i.e. what a node roll does to every env on the node. Then **nothing is
recorded, at any severity**, and the marker and the op are left exactly as they stand — which is
what the stuck-env pass re-drives an env from (``stuck_env.py``). The branch keys on the **reason**,
never on the condition: a node-pressure eviction carries the same condition under
``TerminationByKubelet`` and keeps the error verdict, and a manual ``kubectl delete pod`` carries no
such condition at all. **This module creates no pod and submits no bring-up. Ever** — the re-drive
is the stuck-env pass's, and the whole of this module's part in it is the error it does not write.

**That verdict outlives the pod, for the op instance it was taken under.** The condition is
readable only while the pod object is, and the drain deletes it seconds later: the pod's own
``DELETED`` re-enters this detector, the confirming read 404s to ``absent``, and there is nothing
left to read the eviction off — so the classification alone would decline the error and then record
it moments later anyway. What survives the delete is therefore the **verdict**, remembered
in-process against the op instance it was decided under
(:attr:`~kubecoder_controller.metadata.EnvMetadata.op_instance`, the identity the write half already
re-validates against), so a later departure under that same instance records nothing either.
Nothing about that memory is durable, and a replacement controller inheriting none of it is the
correct inheritance: it boots to the marker, no error, and the stuck-env pass. Its lifetime ends
where the op instance does — a departure under a *later* op is a fresh incident and is recorded as
one — so this is a memory of one eviction, not a suppression of ``absent``.

**The invariant it rests on** (``stuck-env.md``, "the pod-alive marker"): the marker means *under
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

0. **the boot window** (slice 190) — until the lifespan closes it, this detector takes **no**
   verdict at all. The watch's initial list-and-watch is issued with no ``resource_version``
   (``watch.py``), so a boot delivers a synthetic ``ADDED`` for every object that already exists: a
   *"here is what exists"* signal, not a departure signal. Deciding off it races the boot stuck-env
   pass, which reads the same predicate as gate 2 (``stuck_env._is_stuck``) and re-drives rather
   than records — and whichever lands first wins: a departure recorded there latches an error, and
   the latch makes that pass decline the bring-back **forever**, which is how the 2026-08-30 node
   roll left two envs terminally errored. :meth:`DepartureDetector.close_boot_window` shuts the
   window immediately after that pass RETURNS (``app.py``) and never earlier, because the pass is
   what disarms this detector honestly: its bring-back issues a start, whose ``set_op`` clears the
   pod-alive marker, so gate 2 declines for good on every env it re-drove. The corpse arm rides the
   same suppression, deliberately — it is one decision procedure (above), and a second, unguarded
   path for the corpse is exactly what this module refuses to have. Such a corpse still reads
   ``error`` off its own phase and gains its recorded explanation on the first event that touches
   it — at the latest on the first clean stream end, which replays ``on_change`` over every env
   within one ``WATCH_TIMEOUT_SECONDS`` window (``watch.py``).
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
   record the departure, unless it is *planned* — the pod still there to show the Eviction API's
   own ``DisruptionTarget`` reason, or this op instance already having shown it — which records
   nothing; **failed** → record the eviction, naming the corpse's own reason; a failed/timed-out
   read → do nothing, because the detector never latches on an unknown.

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
from the phase and is still announced exactly once, loudly — no worse than before the slice —
but its card carries no explanation. That is the documented price of the marker
(``stuck-env.md``); the fix is *not* to let a failed pod count as evidence.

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
``IMPERATIVE_REQUEST_TIMEOUT_SECONDS`` (k8s.py). Worst case — a resync-replay walking every env-id
the reconnect drives — it is one read per env that has genuinely just lost its pod (marker present,
error-free, cache showing no alive pod), plus the rare lossy-cache blip; the error latch then stops
any repeat. At homelab scale that is a handful of reads, and an apiserver slow enough to matter has
already broken the watch itself, which the crash-only watchdog polices.

**Blast radius.** The composed hook is not a pod-delete hook: it fires for every pod **and service**
event, and from the resync-replay for every env-id the reconnect drives — the caches **∪** the
durably-known records (``watch.py:_replay_env_ids``) — on each stream reconnect (the routine 300 s
server timeout of *both* streams). So the detector runs at moments when no pod event happened at
all, which is exactly what gives a departure lost in a stream gap a second chance. A **port-less
env** (no Service) is inside that reach too, through the durably-known half: it drops out of
``LiveCache.env_ids()`` once its pod is gone, but not out of the replay set.
"""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable
from datetime import UTC, datetime
from functools import partial
from typing import TYPE_CHECKING

from kubecoder_contracts import EnvIssue, IssueSeverity

from .env_gate import JobKind
from .k8s import K8sClient
from .live import LiveCache, PodLiveness, pod_liveness
from .metadata import BRINGUP_OPS, EnvMetadata, EnvOp, MetadataStore
from .pod_alive import pod_snapshot_now

if TYPE_CHECKING:
    from .environment_service import EnvironmentService

logger = logging.getLogger(__name__)

# The two verdicts of the confirming read that are a *departure* — the pod is not there any more.
# ``alive`` is a healthy (or freshly recreated) pod and fires nothing; ``failed`` is a corpse, still
# present, and it is the OTHER incident this module records (:func:`failed_pod_error`).
_DEPARTED = frozenset({PodLiveness.terminating, PodLiveness.absent})

# The pod-level ``status.reason`` k8s writes on a node-pressure eviction. It is the ONE token the
# eviction branch keys off, and it reaches this module on ``LivePod.restart_reason`` (lifted
# unconditionally by ``live._restart_reason``), NOT on the death field — ``live._death_reason``
# excludes ``Evicted`` on purpose (task 01), so the eviction stays this detector's own branch and a
# death never moves the restart facts a client gates its restart announcement on.
#
# Every OTHER terminal cause reaches :func:`failed_pod_error` on ``LivePod.death_reason`` (task 01,
# slice 110): an admission reject (``NodeAffinity``, ``UnexpectedAdmissionError``), or a container
# that terminated. ``death_reason is None`` means the corpse carries no terminal token the
# controller could read — there the message names no cause, and never *claims* the cluster reported
# none (no silence shown). No raw token is ever dumped into the message: it says what happened, in
# words (store.py's curation contract); the log line (:func:`_log_corpse`) is where the token
# belongs.
_EVICTED = "Evicted"

# The ``DisruptionTarget`` reason Kubernetes writes when the **Eviction API** took the pod — the
# route a ``kubectl drain`` goes through, verified on prd (k8s v1.35.6). It is the ONE token that
# makes a departure *planned* here, and it is read off ``LivePod.disruption_reason`` (lifted from
# the pod-level condition, live.py). The condition itself proves nothing: a node-pressure eviction
# carries it too, under ``TerminationByKubelet``, and stays an error.
_EVICTION_API = "EvictionByEvictionAPI"


def departure_error(time: datetime) -> EnvIssue:
    """The honest error text — **one** definition for the departure this detector records.

    It is what the operator actually reads: the detail becomes the env's ``status_reason``
    (store.py), the reason the bot's failed alert gives. So it says what happened — the pod went
    away **without KubeCoder stopping it** — and what to do about it. It claims **no** controller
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


def failed_pod_error(
    restart_reason: str | None, death_reason: str | None, time: datetime
) -> EnvIssue:
    """The honest error text for the **other** eviction flavour: the pod that stayed behind.

    A node-pressure eviction does not remove the pod object — it leaves it in a ``Failed`` phase
    with ``status.reason=Evicted``. That env was already *loud* (``derive_status`` reads a failed
    phase as ``error``, which the bot alerts on, loudly) but **mute**: nothing recorded why, so
    the operator's card and alert explained nothing. This is the explanation, and it is what the
    operator reads — the detail becomes the env's ``status_reason`` (store.py), the reason the
    bot's failed alert gives.

    Two inputs, two questions (see ``_EVICTED`` above). ``restart_reason`` is consulted for ONE
    value — ``Evicted`` — the pod-level eviction token ``live._restart_reason`` lifts
    unconditionally; the eviction branch keys off it. ``death_reason`` (``live._death_reason``,
    task 01) is the terminal cause of the instance that just died — the container's
    ``state.terminated`` and the pod-level tokens the corpse carries beyond ``Evicted``. The detail
    is **curated, never dumped**: it is prose, never a Kubernetes token in a sentence — the token is
    dumped only to the log (:func:`_log_corpse`).

    Three outcomes, each claiming only what this controller knows:

    - ``Evicted`` — the node-pressure eviction, the reason this detector exists for. It gets the
      sentence it deserves.
    - **a named terminal cause** — the corpse carries a death token (an admission reject, a
      container that terminated): the message says Kubernetes reported a terminal reason for the
      death, in operator terms, without naming the raw token or guessing which one it was.
    - **no cause held** — ``death_reason is None``: the corpse carries no terminal token the
      controller could read. The message says the controller has no cause to name, and never that
      the cluster reported none — it read only what ``live._death_reason`` could lift, so it has not
      established silence and cannot allege it.

    It never guesses *"perhaps an eviction"*: an eviction **always** carries pod-level ``Evicted``
    and so always takes the first branch — the other two have thereby established this death was not
    one.

    All three are non-empty prose, and all three name a *dead* pod: env pods are
    ``restartPolicy: Always`` and nothing recreates one, so a failed pod is terminally dead and the
    env stays ``error`` until the operator Starts it."""
    if restart_reason == _EVICTED:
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
    if death_reason is not None:
        return EnvIssue(
            severity=IssueSeverity.error,
            title="the environment's pod died",
            detail=(
                "the environment's pod stopped and Kubernetes will not restart it, and Kubernetes "
                "reported a terminal reason for it — a node failure or the node refusing to run "
                "the pod are the usual ones. The environment is down and will not come back on "
                "its own; Start it to bring it back up."
            ),
            time=time,
        )
    return EnvIssue(
        severity=IssueSeverity.error,
        title="the environment's pod died",
        detail=(
            "the environment's pod stopped and Kubernetes will not restart it, and KubeCoder has "
            "no cause to name for it — a node failure is the usual one. The environment is down "
            "and will not come back on its own; Start it to bring it back up."
        ),
        time=time,
    )


def _log_corpse(
    env_id: str,
    liveness: PodLiveness,
    alive_at: datetime | None,
    restart_reason: str | None,
    death_reason: str | None,
) -> None:
    """The corpse's line in the log — the operator reads it and the error card side by side, and the
    two may not disagree about what killed the pod (slice 082).

    The raw token belongs *here* and nowhere else — the card is deliberately curated and never dumps
    a Kubernetes token, while the log is the surface an operator diagnoses from. But **dumping the
    token is not the same as captioning it as the cause of death**, and only the branches that hold
    a true death cause do the latter:

    - ``Evicted`` (from ``restart_reason``) — the pod-level eviction token, lifted unconditionally.
      It names the cause.
    - **a death token** (``death_reason``, ``live._death_reason``) — the terminal reason of the
      instance that just died. It names the cause too, and dumps the token beside it.
    - **a survived-restart token only** (``restart_reason``, with no death token) —
      ``live._restart_reason`` lifts a container reason from ``last_state.terminated``, i.e. a
      restart the pod **survived** (``OOMKilled``, ``Error``). It is logged verbatim, *as what it
      is* — a past restart reason that says nothing about the death — never captioned as the cause,
      which would send the operator chasing a memory limit for a death it had no part in.
    - **nothing held** — say exactly that. Do not allege the cluster reported nothing (this module
      never read the fields that would say), and do not guess an eviction — an eviction always
      carries ``Evicted`` and takes the first branch."""
    if restart_reason == _EVICTED:
        logger.warning(
            "env %s: the pod died in place, uncommanded — Kubernetes evicted it and the corpse is "
            "still there (%s, alive at %s); pod reason: %s; recording the failed-pod error",
            env_id,
            liveness,
            alive_at,
            restart_reason,
        )
    elif death_reason is not None:
        logger.warning(
            "env %s: the pod died in place, uncommanded — the corpse is still there (%s, alive at "
            "%s); Kubernetes reported the terminal reason %s for the death; recording the "
            "failed-pod error",
            env_id,
            liveness,
            alive_at,
            death_reason,
        )
    elif restart_reason is not None:
        logger.warning(
            "env %s: the pod died in place, uncommanded — the corpse is still there (%s, alive at "
            "%s) and the controller holds no cause for the death; the only reason it holds for "
            "this pod is %s, and that is for an earlier restart the pod survived; recording the "
            "failed-pod error",
            env_id,
            liveness,
            alive_at,
            restart_reason,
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
    while it still holds the job slot (INVARIANT.md, "The pod deletes"). A give-up a stop/kill
    overtook records nothing, and needs to: that supersede's own ``set_op`` has already failed the
    op and marker terms of this same predicate. The store below **appends**
    — it has no overwrite to fall back on and never had a dedup — so removing this gate would not
    make a later message replace an earlier one, it would make the env carry both.

    It reads ``has_error`` — an ``error``-severity entry exists — not "the list is non-empty": an
    env carrying only a warning has recorded no failure, and a departure that happens to it is a
    first incident, not a second."""
    return meta.op in BRINGUP_OPS and not meta.has_error and meta.pod_alive_at is not None


class DepartureDetector:
    """Records an honest ``error`` on an env whose pod went away — or died in place — uncommanded,
    and stays silent where Kubernetes says it took the pod on purpose (slice 217).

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
        # Gate 0 — the boot window (slice 190), open from construction. An ``Event`` because the
        # closer runs on the lifespan's thread and every reader is a watch thread.
        self._armed = threading.Event()
        # The PLANNED verdict, per env, for the op instance it was taken under (slice 217) — see
        # the module docstring for why the verdict and not the condition is what has to survive.
        # Its lock is a LEAF: held across a single dict operation and nothing else, and taken by
        # both watch threads, which enter the same hook for the same env.
        self._planned: dict[str, tuple[EnvOp, datetime]] = {}
        self._planned_lock = threading.Lock()

    def close_boot_window(self) -> None:
        """Arm the detector — the boot stuck-env pass has returned, so every env it could bring
        back has had its start issued and the verdicts from here on are about events rather than
        about the boot re-delivery (gate 0, slice 190). Called once, from the lifespan (``app.py``),
        and idempotent.

        It closes the window on a **call**, not on cluster traffic: a fleet that goes quiet the
        instant boot ends still leaves the detector armed, and the next event carrying a genuine
        departure records it exactly as it did before this gate existed."""
        self._armed.set()

    def _remember_planned(self, env_id: str, observed_under: tuple[EnvOp, datetime]) -> None:
        with self._planned_lock:
            self._planned[env_id] = observed_under

    def _planned_under(self, env_id: str, observed_under: tuple[EnvOp, datetime]) -> bool:
        """Has this env's departure already been classified planned under this very op instance?

        Keyed by the instance and by nothing else, which is what makes it need no re-validation of
        its own: ``set_op`` refreshes ``op_set_at`` on every call, so a Stop, a Retry and the
        stuck-env pass's own Start each move the instance, and a verdict remembered under the old
        one can never match again. A stale entry is dropped rather than kept — the memory's lifetime
        IS the op instance."""
        with self._planned_lock:
            remembered = self._planned.get(env_id)
            if remembered == observed_under:
                return True
            self._planned.pop(env_id, None)
            return False

    def check(self, env_id: str) -> None:
        """Record the honest error if ``env_id``'s pod is gone, dying, or dead under a bring-up that
        had already seen it alive — unless the Eviction API took it, which records nothing (slice
        217). A no-op otherwise.

        Never raises: it runs on the watch thread, where one env's failure — a store error, an
        apiserver blip on the confirming read — must not take the caller down. A failed
        confirmation records nothing; the next hook entry retries."""
        # Gate 0 — the boot window: no verdict of either kind off the watch's initial
        # list-and-watch, which re-delivers what the controller FOUND rather than reporting that
        # anything left. Ahead of the cache read because it decides more, for less.
        if not self._armed.is_set():
            return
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
        # decides whether a durable, LOUD error is latched on an env. Its outcomes are logged HERE,
        # at the call site, and not inside ``pod_snapshot_now`` — the marker's stamp takes the very
        # same read for the opposite reason (may I write durable evidence?), and one line at the
        # shared seam could not tell an operator which branch of this slice was even running.
        pod = pod_snapshot_now(self._k8s, env_id)
        liveness = pod_liveness(pod)
        if liveness is PodLiveness.failed:
            # A corpse is present by definition (``pod_liveness`` classifies ``None`` as absent), so
            # its own reasons are in hand — no second read against a world that has moved on.
            # ``restart_reason`` carries the eviction token; ``death_reason`` (task 01) the terminal
            # cause of the instance that just died.
            record: Callable[[datetime], EnvIssue] = partial(
                failed_pod_error, pod.restart_reason, pod.death_reason
            )
        elif liveness in _DEPARTED:
            if pod is not None and pod.disruption_reason == _EVICTION_API:
                # PLANNED (slice 217): Kubernetes says it took this pod away on purpose, through
                # the Eviction API a ``kubectl drain`` calls. Nothing is recorded at any severity,
                # so the marker and the op stand — the record the stuck-env pass re-drives from
                # (``stuck_env.py``). This log line is the whole of what the incident writes
                # down — the env's own transition off ``running`` still rides the reconcile
                # that follows the hook (``context.py``).
                # Remembered against the op instance BEFORE returning, because the condition is
                # readable only while the pod object is and the drain deletes it seconds later.
                self._remember_planned(env_id, observed_under)
                logger.info(
                    "env %s: the pod is going away under a PLANNED eviction (%s, alive at %s); "
                    "Kubernetes gives the reason %s — recording nothing and leaving the marker, "
                    "which is what the stuck-env pass re-drives an env from",
                    env_id,
                    liveness,
                    alive_at,
                    pod.disruption_reason,
                )
                return
            if self._planned_under(env_id, observed_under):
                # The same eviction, one event later: the pod is gone now, so its condition is
                # gone with it and only the remembered verdict says what happened. Same outcome,
                # same reasons — the record is left exactly as the classification left it.
                logger.info(
                    "env %s: the pod is gone (%s, alive at %s) under the PLANNED eviction already "
                    "classified for this op — recording nothing and leaving the marker",
                    env_id,
                    liveness,
                    alive_at,
                )
                return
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
        # present) and publishes it, which IS the notification: the bot reads that arrival at
        # ``error`` and announces it loudly.
        #
        # TWO incidents, TWO lines — the same split the two curated error texts make one layer up
        # (``failed_pod_error`` vs ``departure_error``). One line carrying a liveness field for both
        # would leave the log contradicting the error card the operator is reading beside it: a
        # corpse is *still there* and a departed pod is *gone*, and only one of them ever names a
        # cause.
        if liveness is PodLiveness.failed:
            _log_corpse(env_id, liveness, alive_at, pod.restart_reason, pod.death_reason)
        else:
            logger.warning(
                "env %s: the pod went away, uncommanded (%s, alive at %s); recording the departure "
                "error",
                env_id,
                liveness,
                alive_at,
            )
