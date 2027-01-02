"""Live k8s state — the in-memory cache the watch feeds, and the normalised snapshots it
holds.

The watch (D002) is the *only* source of pod/env runtime state. Rather than keep raw
``V1Pod``/``V1Service`` objects around, it extracts the few fields the ``Environment``
projection needs into small dataclasses (:class:`LivePod`, :class:`LiveService`). This
keeps the store + status derivation testable without importing the k8s client and without
constructing model objects.
"""

from __future__ import annotations

import json
import threading
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import StrEnum
from ipaddress import ip_address
from typing import Any

from kubecoder_contracts import ImageCarrierKind, WorkerStatus

from .constants import (
    CATALOG_IMAGE_VOLUMES_ANNOTATION,
    CATALOG_IMAGES_ANNOTATION,
    DEPLOYMENT_ID_ANNOTATION,
    OVERFLOW_LEASE_ANNOTATION,
    SECRET_CHECKSUMS_ANNOTATION,
    SHARED_REPO_VOLUME_PREFIX,
)
from .metadata import ReadyWatermark


@dataclass(frozen=True)
class ContainerTermination:
    """One container run's end, as the pod's own status reports it: the ``terminated`` state's
    ``reason`` (``OOMKilled``, ``Error``, ``Completed``), ``exit_code`` and ``finished_at``,
    verbatim. Each is ``None`` where the status carries none — never a synthesized cause."""

    reason: str | None
    exit_code: int | None
    finished_at: datetime | None


@dataclass(frozen=True, order=True)
class DigestPin:
    """One image the pod's spec carries at a digest (D274): what carries it and under which name,
    the image its catalog entry wrote — repository and tag — and the digest composed."""

    kind: ImageCarrierKind
    name: str
    image: str
    digest: str


@dataclass(frozen=True)
class LivePod:
    phase: str  # k8s pod phase (Pending/Running/Succeeded/Failed/Unknown)
    ready: bool  # the pod Ready condition (AND of all containers)
    node_name: str | None = None
    started_at: datetime | None = None
    restart_count: int = 0
    # The highest restart count any ONE container reports on a pod that has NEVER been Ready — the
    # native service sidecars included (slice 142, #531) — and 0 on a pod that has been Ready,
    # whose k8s counter cannot be split at the Ready it lost (:func:`_crash_loop_restarts`). Three
    # things separate it from ``restart_count`` above, which stays what it is (``pod.restartCount``
    # on the wire and one third of the restart facts a client announces a restart from): it is a
    # max rather than a sum, so N containers restarting once each never read as one container
    # looping N times; it sees the sidecars, which contribute nothing to that sum; and it says
    # nothing at all about a pod that has served. It exists for :func:`crash_loop_kind` and nothing
    # else.
    crash_loop_restarts: int = 0
    # Every container's OWN restart count, keyed by container name — the native service sidecars
    # (``status.init_container_statuses``) beside the main containers (slice 184). A raw POSITION,
    # not a verdict: the last-Ready watermark (``ready_watermark.py``) records it durably and the
    # crash-loop delta of a pod that HAS served subtracts one from another. Per-container for the
    # two reasons ``crash_loop_restarts`` is a max rather than a sum — a sum reads three containers
    # restarting once each as one container looping three times, and ``restart_count`` above cannot
    # see a sidecar at all. A frozenset of pairs rather than a dict: this dataclass is frozen and
    # its instances are handed out of ``LiveCache`` to several threads at once.
    container_restarts: frozenset[tuple[str, int]] = frozenset()
    # Each native sidecar's MOST RECENT termination, keyed by container name — the tool, service,
    # samba and image-builder containers alike (an init container the spec gives ``restartPolicy:
    # Always``). The run that just ended (``state.terminated``) where the container is down right
    # now, else the previous run's (``last_state.terminated``). RAW, like ``container_restarts``
    # above: a clean exit is recorded as it stands, and a sidecar that has never terminated is
    # absent. The main containers' restart cause stays ``restart_reason`` below.
    sidecar_terminations: frozenset[tuple[str, ContainerTermination]] = frozenset()
    # The memory limit each container's SPEC declares (``resources.limits.memory``), keyed by
    # container name, as the pod carries the quantity (``"1Gi"``). A container declaring none is
    # absent.
    container_memory_limits: frozenset[tuple[str, str]] = frozenset()
    deleting: bool = False  # deletion_timestamp set → terminating
    pod_ip: str | None = None  # in-cluster IP the controller reaches the worker on (R14)
    # Why the pod *involuntarily* restarted (slice 007, #14): the raw k8s reason string
    # (OOMKilled/Error/CrashLoopBackOff/Evicted) and the last-terminated exit code where one
    # applies. Both None on a clean pod (a clean exit-0/Completed carries no reason).
    restart_reason: str | None = None
    restart_exit_code: int | None = None
    # Why the pod *died* (slice 110, #211): the terminal reason of the instance that just died —
    # container `state.terminated`, or a pod-level `status.reason` terminal token the corpse carries
    # beyond `Evicted` (an admission reject's `NodeAffinity`). Kept DISTINCT from restart_reason on
    # purpose: that answers "why did it *restart*" and rides the projected `Environment` as the
    # fact a restart is announced from, which must not move on a death. Both None where the corpse
    # carries no terminal token (the #213 posture — never a synthesized cause).
    death_reason: str | None = None
    death_exit_code: int | None = None
    # The raw `state.waiting.reason` of the first container in a waiting state (init or main)
    # plus that container's image as its catalog entry wrote it — never a digest the controller
    # composed it at (slice 031, #78; D274). RAW extraction only — the curation into a friendly
    # status_reason phrase happens at projection time (store.py), not here. Both None on a pod
    # with no waiting container (a ready/running pod).
    waiting_reason: str | None = None
    waiting_image: str | None = None
    # A pod-level "cannot be scheduled" signal (slice 110, #211): True iff the pod carries a
    # `status.conditions[type=PodScheduled, status=False, reason=Unschedulable]`. This is a DISTINCT
    # location from the container `waiting_reason` above — an unschedulable pod (affinity/taint/
    # resource starvation) names no waiting container. RAW/instantaneous, like `waiting_reason`: the
    # extraction records the condition and decides nothing — the wedged-`error` verdict is
    # :func:`wedged_reason` below, and the operator prose is the projection's (store.py). False on
    # any pod without that exact condition — a normally-scheduling or already-scheduled pod.
    unschedulable: bool = False
    # Why Kubernetes disrupted this pod DELIBERATELY (slice 217): the ``reason`` on the pod-level
    # ``status.conditions[type=DisruptionTarget]``, verbatim. A reason rather than a boolean because
    # both eviction flavours carry that same condition and only the reason tells them apart —
    # ``EvictionByEvictionAPI`` for the Eviction API a ``kubectl drain`` goes through,
    # ``TerminationByKubelet`` for a node-pressure eviction — and the departure detector treats only
    # the first as planned (``departure.py``). ``None`` on a pod k8s did not deliberately disrupt,
    # including one a plain ``kubectl delete pod`` removed: that sets no such condition. RAW, like
    # ``unschedulable`` above — the extraction records the reason and decides nothing.
    disruption_reason: str | None = None
    # The deployment that composed this pod (D156, slice 083): the DEPLOYMENT_ID_ANNOTATION value,
    # verbatim. ``None`` when the pod carries no stamp — a pod composed before the slice — which the
    # boot roll must be able to tell apart from "some *other* deployment's id" (both are stale, but
    # only one has an id to name), so it is never defaulted to the empty string.
    deployment_id: str | None = None
    # The overflow lease the pod carries (slice 240): the OVERFLOW_LEASE_ANNOTATION value — the id
    # of the timer whose scheduled run started it above the node's cap — else ``None``.
    overflow_lease: str | None = None
    # What the pod reads from a Secret only at its start (:func:`start_secret_references`), and the
    # SECRET_CHECKSUMS_ANNOTATION value, verbatim: the checksum of each such value as the pod
    # started with it, or ``None`` on a pod composed before there were checksums. The boot roll
    # compares the two with what the cluster holds now (:mod:`.secret_checksums`). No checksum
    # belongs in a log line, so the repr leaves them out.
    start_secrets: frozenset[tuple[str, str | None]] = frozenset()
    secret_checksums: str | None = field(default=None, repr=False)
    # Every container name the pod's SPEC declares — main containers plus the native sidecars
    # (slice 142, #447). What composition actually built, read back off the pod: the projection
    # reads the ON-DISK config, which can name a service the running pod was not composed with (a
    # mid-edit file, or a recovery env's own), and it holds no k8s client to re-derive that, so it
    # filters the projected service list against these names instead.
    container_names: frozenset[str] = frozenset()
    # Each shared clone the pod's spec overmounts on ``/work`` (D122), as ``(mount path, repo
    # slug)`` — ``("/work/libs/thing", "jdoe-thing")``. Read back off the pod for the same reason
    # as ``container_names``: the on-disk config can name shared repos this pod was not composed
    # with, and the project listing of a running env walks what the pod was composed with.
    shared_repo_mounts: frozenset[tuple[str, str]] = frozenset()
    # Each container and image volume composed at a digest (D274): the composer's annotation entry
    # joined with the digest the spec's own reference carries. What the image-drift read compares
    # with the digest each tag resolves to now. One composed as written carries no digest and is
    # absent.
    pinned_images: frozenset[DigestPin] = frozenset()
    # ``metadata.uid`` — the apiserver's identity for this pod OBJECT, which a same-named
    # replacement never inherits (slice 184). It is what lets a durable fact about a pod say which
    # pod it is about: the last-Ready watermark records it, and a reader holding a different pod
    # reads that watermark as absent rather than subtracting one pod's counters from another's
    # (``ready_watermark.py``). Raw and tolerant, like ``deployment_id`` above — never invented,
    # ``None`` on an object that carries none (only a hand-built one does; the apiserver assigns a
    # uid to every pod it accepts).
    uid: str | None = None


@dataclass(frozen=True)
class LiveService:
    # The first address the load balancer assigned, of either family; held for the env's lifetime.
    load_balancer_ip: str | None = None
    # The first IPv4 one, whatever order they come in — the address a link can carry.
    ipv4: str | None = None


# The k8s pod phases that mean the pod is dead for good. THE definition in the tree: status.py
# derives ``error`` from it and :func:`pod_liveness` classifies a corpse with it — a second copy
# anywhere would let the two drift apart. ``Succeeded`` is unreachable (env pods are
# ``restartPolicy: Always``), so ``Failed`` is the whole set.
FAILED_PHASES = {"Failed"}

# The pod-level `PodScheduled` condition reason the extraction lifts onto
# ``LivePod.unschedulable``, reused by :func:`wedged_reason` as the blocking-reason token it
# reports for that case (it is a pod condition, not a container waiting reason, so it cannot be a
# member of the set below).
UNSCHEDULABLE_REASON = "Unschedulable"

# The pod-level condition Kubernetes writes when it disrupted the pod **deliberately**, whose
# ``reason`` the extraction lifts onto ``LivePod.disruption_reason``. Observed on prd (k8s v1.35.6)
# on every pod a ``kubectl drain`` evicts.
DISRUPTION_TARGET_CONDITION = "DisruptionTarget"

# Container `state.waiting` reasons that are definitionally terminal: none self-resolves without an
# operator fix + a pod recreate, so deriving `error` from them cannot flicker back to healthy
# (slice 110, R2). Curated conservatively — `ImagePullBackOff`/`ErrImagePull` stay OUT by operator
# ruling (a stuck pull can self-heal and is already visible via the "Image pull failed: …"
# status_reason; slice 110 qa_log Q3), as do the still-coming-up reasons (`ContainerCreating`,
# `PodInitializing`, `Pulling`). THE definition, like ``FAILED_PHASES`` above: both consumers
# resolve through :func:`wedged_reason` — a second copy of this set anywhere would let status and
# its explanation drift apart.
TERMINAL_WAITING_REASONS = {
    "CreateContainerConfigError",
    "CreateContainerError",
    "InvalidImageName",
}


def wedged_reason(pod: LivePod) -> str | None:
    """The blocking reason of a wedged-Pending pod, or ``None`` for a pod that is not wedged.

    THE terminal-waiting predicate (slice 110): one detection drives both surfaces —
    ``derive_status`` turns a non-``None`` answer into ``error``, and the store's error
    producer files the explaining issue entry from the same answer — so the status and its
    explanation cannot disagree. Pure and instantaneous over the extracted snapshot (no
    clock, no stored verdict — D046): the verdict self-clears the moment the pod is
    unblocked or replaced.

    Gated on the ``Pending`` phase: the wedge this predicate makes visible is the pod that
    never got its containers started (#211-B). A pod past ``Pending`` keeps today's
    derivation (conservative — R2).
    """
    if pod.phase != "Pending":
        return None
    if pod.waiting_reason in TERMINAL_WAITING_REASONS:
        return pod.waiting_reason
    if pod.unschedulable:
        return UNSCHEDULABLE_REASON
    return None


# How many restarts with no Ready in between make a Running pod a crash loop rather than a bring-up
# hiccup (slice 142, #531). Three is the deliberate line — kubelet's back-off doubles from 10s, so a
# third such restart means the container has been failing for the better part of a minute, while a
# bring-up that stumbles once or twice and then comes up is never called an error.
#
# ONE number for both halves of :func:`crash_loop_kind` (slice 184, #551), not two: what it is
# about is the restarts, and both halves count restarts taken with no Ready in between — whether
# the pod ever served changes only where that count comes from.
CRASH_LOOP_RESTART_THRESHOLD = 3


class CrashLoop(StrEnum):
    """Which crash loop a pod is in — the answer :func:`crash_loop_kind` gives.

    The same pathology over two populations, told apart by where the count comes from:
    ``never_ready`` reads the pod's own k8s counter (:func:`_crash_loop_restarts`), ``was_ready``
    subtracts the durable last-Ready watermark from where the counters stand now
    (:func:`_restarts_since_last_ready`). Both derive ``error``, and the store keeps one curated
    prose per member — "the environment never becomes ready" is false of a pod that served."""

    never_ready = "never_ready"
    was_ready = "was_ready"


def _restarts_since_last_ready(pod: LivePod, watermark: ReadyWatermark | None) -> int:
    """The restarts the worst-off container of ``pod`` has taken since the watermark was stamped —
    which is to say since the pod was last Ready (``ready_watermark.py``). 0 where no baseline
    applies.

    A max over the per-container deltas, for the reason :func:`_crash_loop_restarts` is a max: N
    containers restarting once each is not one container looping N times. A container the watermark
    does not name counts from 0 — that is where a counter starts, and a Ready pod has a status for
    every container it runs, so the case is a container the pod did not have when it last served.

    THE IDENTITY GATE, and the whole reason the watermark names its pod: a replacement pod starts
    k8s' counters at zero, so subtracting a position across a pod replacement measures one pod's
    history against another's — below the live position it invents a loop out of restarts this pod
    never took, above it the delta goes negative, which reads as "not looping" and silences that env
    for as long as the pod lives. A watermark that does not name THIS pod object is therefore
    declined outright, and nothing else clears it: an op change is not a pod change
    (``metadata.EnvMetadata``)."""
    if watermark is None or watermark.pod_uid != pod.uid:
        return 0
    return max(
        (count - watermark.restarts.get(name, 0) for name, count in pod.container_restarts),
        default=0,
    )


def crash_loop_kind(pod: LivePod, watermark: ReadyWatermark | None) -> CrashLoop | None:
    """Which crash loop the pod is in — up and stuck restarting a container instead of being Ready
    — or ``None`` for a pod that is not looping.

    THE crash-loop predicate (slice 142, #531; slice 184, #551), in the shape :func:`wedged_reason`
    established: one detection drives both surfaces — ``derive_status`` turns a non-``None`` answer
    into ``error`` and the store's error producer files the explaining entry off the same answer, so
    the status and its explanation cannot disagree.

    The VERDICT is never stored (D046): it is re-derived on every read and gone on the first read
    after the pod goes Ready or is replaced. What is durable is the watermark it subtracts, and a
    pod that comes back Ready re-stamps that (``ready_watermark.py``), which takes the delta below
    to zero — so nothing sticky survives a recovery.

    Every term is present-tense — a *history* of restarts is not a diagnosis, which is why neither
    counted signal is the cumulative k8s number: :func:`_crash_loop_restarts` is that number only
    for a pod that has never been Ready, and :func:`_restarts_since_last_ready` splits it at the
    last Ready for a pod that has served. Both hold steady through a back-off cycle, which is what
    lets this ignore ``waiting_reason``: a looping container sits in ``CrashLoopBackOff`` only
    *between* attempts, so reading it would flap the env ``error``↔``starting`` and every flap is a
    loud error card.

    A pod that has served reaches this ONLY through the watermark, because k8s keeps a container's
    last run alone: with no watermark for the live pod there is no baseline, no delta, and that env
    reads exactly as it did before the watermark existed. Absence is not evidence. An env that
    serves BETWEEN crashes is still not looping — it goes Ready, which re-stamps."""
    if pod.phase != "Running" or pod.ready:
        return None
    if pod.crash_loop_restarts >= CRASH_LOOP_RESTART_THRESHOLD:
        return CrashLoop.never_ready
    if _restarts_since_last_ready(pod, watermark) >= CRASH_LOOP_RESTART_THRESHOLD:
        return CrashLoop.was_ready
    return None


class PodLiveness(StrEnum):
    """How an env's pod reads to the controller — the ONE alive/terminating/failed decision, taken
    over a :class:`LivePod` (or its absence) and nowhere else (slice 082).

    It lives here, next to the raw-k8s-object extraction it is derived from, so every consumer —
    the pod-alive marker (``pod_alive.py``), the last-Ready restart watermark
    (``ready_watermark.py``), the departure detector, the imperative ``create_pod`` seam — asks the
    same question and gets the same answer. Nobody re-derives "is this pod dead"
    from a raw object of their own.

    ``alive`` = present, **not terminating**, **not failed**. ``Pending`` and ``Running`` both
    count, ready or not: a pod evicted before it ever went Ready still existed. The two exclusions
    are load-bearing — a dying pod (a ``/stop`` → ``/start`` restart still tearing the old pod
    down) and a corpse (an evicted pod the operator is retrying against) are **not** evidence that
    the env's pod is up.
    """

    absent = "absent"
    alive = "alive"
    terminating = "terminating"  # a deletion timestamp is set — the pod is on its way out
    failed = "failed"  # a corpse (Failed phase, e.g. an eviction) — present, but dead


def pod_liveness(pod: LivePod | None) -> PodLiveness:
    """Classify an env's pod (from the cache, or from a fresh :func:`live_pod_from_obj`)."""
    if pod is None:
        return PodLiveness.absent
    if pod.deleting:
        return PodLiveness.terminating
    if pod.phase in FAILED_PHASES:
        return PodLiveness.failed
    return PodLiveness.alive


def _get(obj: Any, *path: str) -> Any:
    """Walk attribute/key ``path`` on a k8s model object *or* a plain dict, tolerating
    missing links (returns None)."""
    cur = obj
    for key in path:
        if cur is None:
            return None
        cur = cur.get(key) if isinstance(cur, dict) else getattr(cur, key, None)
    return cur


# Container `last_state.terminated` reasons that signal a clean stop (no restart reason).
_CLEAN_TERMINATED_REASONS = {"Completed"}
# `state.waiting` reasons that signal an involuntary restart / crash back-off.
_INVOLUNTARY_WAITING_REASONS = {"CrashLoopBackOff"}


def _as_datetime(value: Any) -> datetime | None:
    """Normalise a k8s timestamp to a ``datetime`` that compares against another one. The client
    hands these back as ``datetime`` (model objects) or RFC3339 strings (dict fixtures), and k8s
    emits UTC either way — so a value carrying no zone is read as UTC rather than left naive, which
    would raise on comparison against an aware one. Returns None for a missing/unparseable value so
    callers can fall back without raising."""
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
    if not isinstance(value, datetime):
        return None
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


def _terminated_is_involuntary(terminated: Any) -> bool:
    """A container `last_state.terminated` is involuntary unless it exited cleanly (exit 0
    / reason Completed).

    A present, non-``Completed`` reason (e.g. ``Error``/``OOMKilled``) is involuntary even
    when no ``exit_code`` is reported; only a clean reason or — absent any reason — a zero /
    missing exit code is treated as clean.
    """
    reason = _get(terminated, "reason")
    exit_code = _get(terminated, "exit_code")
    if reason is not None:
        return reason not in _CLEAN_TERMINATED_REASONS
    if exit_code in (None, 0):
        return False
    return True


def _restart_reason(obj: Any) -> tuple[str | None, int | None]:
    """Derive the involuntary-restart ``(reason, exit_code)`` for a pod, or ``(None, None)``
    for a clean pod (slice 007, CT-07).

    Pod-level ``Evicted`` wins as a pod-wide reason. Otherwise scan the container statuses:
    an active ``state.waiting`` back-off (CrashLoopBackOff) is preferred over a past
    ``last_state.terminated`` (the pod is actively crash-looping), and across terminated
    containers the most-recent non-clean one (by ``finished_at``) wins.
    """
    if _get(obj, "status", "reason") == "Evicted":
        return "Evicted", None

    container_statuses = _get(obj, "status", "container_statuses") or []

    waiting_reason: str | None = None
    best_terminated_reason: str | None = None
    best_terminated_exit_code: int | None = None
    best_finished_at: datetime | None = None
    seen_terminated = False
    for cs in container_statuses:
        wreason = _get(cs, "state", "waiting", "reason")
        if wreason in _INVOLUNTARY_WAITING_REASONS:
            waiting_reason = wreason
        terminated = _get(cs, "last_state", "terminated")
        if terminated is not None and _terminated_is_involuntary(terminated):
            finished_at = _as_datetime(_get(terminated, "finished_at"))
            if (
                not seen_terminated
                or best_finished_at is None
                or (finished_at is not None and finished_at >= best_finished_at)
            ):
                best_terminated_reason = _get(terminated, "reason")
                best_terminated_exit_code = _get(terminated, "exit_code")
                best_finished_at = finished_at
            seen_terminated = True

    if waiting_reason is not None:
        return waiting_reason, None
    if best_terminated_reason is not None:
        return best_terminated_reason, best_terminated_exit_code
    return None, None


def _death_reason(obj: Any) -> tuple[str | None, int | None]:
    """Derive the death/terminal ``(reason, exit_code)`` for a corpse — why the instance that
    just died did — or ``(None, None)`` when it carries no terminal token (slice 110, #211).

    Distinct from :func:`_restart_reason`, which answers the *survived-restart* question off
    ``state.waiting.CrashLoopBackOff`` + ``last_state.terminated`` (the **previous** instance). This
    reads the two places the *just-died* reason actually lives, **pod-level winning**:

    - **Pod-level** ``status.reason`` — any terminal token the corpse carries **beyond**
      ``Evicted`` (an admission reject's ``NodeAffinity`` / ``UnexpectedAdmissionError``).
      ``Evicted`` is excluded on purpose: it stays the departure detector's own branch via
      :func:`_restart_reason`, so the death field must not duplicate it. Carries no exit code.
    - **Container** ``state.terminated`` — the terminal state of the instance that just died (NOT
      ``last_state.terminated``, the previous survived instance). A clean stop (``Completed`` /
      exit 0) is reused as the involuntary guard, so it is not a death cause. Carries the exit code.

    Pod-level wins because it names the pod-wide cause (the admission verdict, or whatever else the
    node reported for the pod as a whole); a container's own terminal reason under such a pod is
    only a fallout of it. Read whichever fields exist — where the corpse carries neither, yield
    ``(None, None)``, the same outcome as today; never synthesize a cause (the #213 posture)."""
    pod_reason = _get(obj, "status", "reason")
    if pod_reason is not None and pod_reason != "Evicted":
        return pod_reason, None

    for cs in _get(obj, "status", "container_statuses") or []:
        terminated = _get(cs, "state", "terminated")
        if terminated is not None and _terminated_is_involuntary(terminated):
            return _get(terminated, "reason"), _get(terminated, "exit_code")
    return None, None


def _waiting(obj: Any, catalog_images: dict[str, str]) -> tuple[str | None, str | None]:
    """The ``(reason, image)`` of the first container in a ``state.waiting`` state, scanning
    init containers before main containers (an init-container image pull blocks the pod and
    runs first). Returns ``(None, None)`` for a pod with no waiting container (slice 031, #78).

    Raw extraction only: the raw k8s reason token (Pulling/ImagePullBackOff/ContainerCreating
    …) is returned verbatim; the curation into a friendly phrase is the projection's job. The
    image is the status's own unless ``catalog_images`` names the container: the status carries
    the digest a facility image was composed at (D274)."""
    init_statuses = _get(obj, "status", "init_container_statuses") or []
    container_statuses = _get(obj, "status", "container_statuses") or []
    for cs in [*init_statuses, *container_statuses]:
        wreason = _get(cs, "state", "waiting", "reason")
        if wreason:
            return wreason, catalog_images.get(_get(cs, "name"), _get(cs, "image"))
    return None, None


def _catalog_images(annotations: dict[str, str], annotation: str) -> dict[str, str]:
    """One of the composer's two catalog-image annotations — container or volume name → the image
    its catalog entry wrote — or ``{}`` on a pod without a readable one."""
    raw = annotations.get(annotation)
    if raw is None:
        return {}
    try:
        value = json.loads(raw)
    except ValueError:
        return {}
    return value if isinstance(value, dict) else {}


def _condition(obj: Any, condition_type: str) -> Any:
    """The pod's ``condition_type`` condition, or None on a pod that carries none yet."""
    for condition in _get(obj, "status", "conditions") or []:
        if _get(condition, "type") == condition_type:
            return condition
    return None


def _crash_loop_restarts(obj: Any) -> int:
    """The highest restart count any one container reports on a pod that has NEVER been Ready,
    scanning the native sidecars (``status.init_container_statuses``) beside the main containers
    (slice 142) — restarts taken with no Ready in between, which is what :func:`crash_loop_kind`
    asks of a pod that has never served.

    The raw ``restart_count`` is not that number on its own: k8s counts restarts over the pod's
    whole life and never resets it, so a long-lived env OOM-killed three times over three days
    carries the same three as a container dying every 40 seconds — and for the 5-10s the readiness
    probe takes after a restart the two snapshots are otherwise identical. On a pod that has never
    been Ready the two coincide: every restart it counts was taken with no Ready in between.

    Which pod this is comes off its own conditions. ``Ready`` cannot turn True before
    ``Initialized`` does — a container is not ready before it runs, and it does not run before the
    regular init containers finish — so a ``Ready`` transition no younger than ``Initialized``'s is
    one the pod has carried, False, for its whole life. Anything else counts 0: k8s keeps only the
    last run, so nothing in the snapshot can split the counter at the Ready a pod that served lost,
    and that env stays as silent as it is today rather than being called an error over restarts it
    recovered from weeks ago.

    A container currently terminated CLEANLY is skipped whatever its history: a *regular* init
    container (``home-seed``) is retried on failure with its restart count incrementing, and once it
    succeeds that count stays frozen in the pod's status for the pod's whole life.

    snake_case only, like :func:`_waiting` above and unlike :func:`_container_names` below: only the
    pod **spec** reaches this module camelCase (the composer writes that body itself), while the
    status subresource is a client model object in production and snake_case in the fakes."""
    ready_at = _as_datetime(_get(_condition(obj, "Ready"), "last_transition_time"))
    initialized_at = _as_datetime(_get(_condition(obj, "Initialized"), "last_transition_time"))
    if ready_at is None or initialized_at is None or ready_at > initialized_at:
        return 0
    statuses = [
        *(_get(obj, "status", "init_container_statuses") or []),
        *(_get(obj, "status", "container_statuses") or []),
    ]
    counts = []
    for cs in statuses:
        terminated = _get(cs, "state", "terminated")
        if terminated is not None and not _terminated_is_involuntary(terminated):
            continue
        counts.append(int(_get(cs, "restart_count") or 0))
    return max(counts, default=0)


def _container_restarts(obj: Any) -> frozenset[tuple[str, int]]:
    """Each container's own ``restart_count`` paired with its name — the native sidecars
    (``status.init_container_statuses``) beside the main containers (slice 184).

    Raw, unlike :func:`_crash_loop_restarts` above: it reads no condition and skips no container,
    because it answers *where does the counting stand* rather than *is this pod looping*. The two
    exclusions that function makes by hand fall out of the subtraction its consumers do instead — a
    completed init container's frozen count stands identically on both sides of a delta, and so
    does the history of a pod that has served.

    snake_case only, like :func:`_waiting` and :func:`_crash_loop_restarts`: the status subresource
    is a client model object in production and snake_case in the fakes. A status carrying no
    ``name`` is dropped — a position has to be keyed to a container to be subtracted from.
    """
    statuses = [
        *(_get(obj, "status", "init_container_statuses") or []),
        *(_get(obj, "status", "container_statuses") or []),
    ]
    return frozenset(
        (name, int(_get(cs, "restart_count") or 0)) for cs in statuses if (name := _get(cs, "name"))
    )


def _spec_init_containers(obj: Any) -> list[Any]:
    """The pod spec's init containers — the native sidecars and the run-to-completion inits.

    BOTH spellings of the list are read, exactly as ``capacity._pod_committed_bytes`` reads them:
    :func:`_get` walks keys and attributes literally and converts no case, the composed pod body is
    a plain dict keyed ``initContainers`` and production hands this function a ``V1Pod`` model
    object whose attribute is ``init_containers``. A single-spelling read would pass the whole suite
    against the dict-shaped fake and lose every sidecar in the cluster."""
    return _get(obj, "spec", "initContainers") or _get(obj, "spec", "init_containers") or []


def _spec_containers(obj: Any) -> list[Any]:
    """Every container the pod's ``spec`` declares — ``spec.containers`` plus the native sidecars,
    which are init containers (slice 142)."""
    return [*(_get(obj, "spec", "containers") or []), *_spec_init_containers(obj)]


def _sidecar_terminations(obj: Any) -> frozenset[tuple[str, ContainerTermination]]:
    """Each native sidecar's most recent termination, off ``status.init_container_statuses``.

    WHICH init containers are sidecars comes off the spec: Kubernetes makes an init container a
    sidecar by its ``restartPolicy: Always``, read in both spellings for the reason
    :func:`_spec_init_containers` gives. The status is snake_case only, like
    :func:`_container_restarts`."""
    sidecars = {
        _get(container, "name")
        for container in _spec_init_containers(obj)
        if (_get(container, "restartPolicy") or _get(container, "restart_policy")) == "Always"
    }
    found: set[tuple[str, ContainerTermination]] = set()
    for cs in _get(obj, "status", "init_container_statuses") or []:
        name = _get(cs, "name")
        if not name or name not in sidecars:
            continue
        terminated = _get(cs, "state", "terminated") or _get(cs, "last_state", "terminated")
        if terminated is None:
            continue
        found.add(
            (
                name,
                ContainerTermination(
                    reason=_get(terminated, "reason"),
                    exit_code=_get(terminated, "exit_code"),
                    finished_at=_as_datetime(_get(terminated, "finished_at")),
                ),
            )
        )
    return frozenset(found)


def _container_memory_limits(obj: Any) -> frozenset[tuple[str, str]]:
    """Each ``(container, memory limit)`` of a spec container declaring
    ``resources.limits.memory``."""
    found: set[tuple[str, str]] = set()
    for container in _spec_containers(obj):
        name = _get(container, "name")
        limit = _get(container, "resources", "limits", "memory")
        if name and limit is not None:
            found.add((name, str(limit)))
    return frozenset(found)


def _container_names(obj: Any) -> frozenset[str]:
    """Every container name the pod's ``spec`` declares."""
    names = (_get(container, "name") for container in _spec_containers(obj))
    return frozenset(name for name in names if name)


def _shared_repo_mounts(obj: Any) -> frozenset[tuple[str, str]]:
    """Each ``(mount path, repo slug)`` a container of the pod mounts a ``sharedrepo-<repo-slug>``
    volume at. Every container that mounts ``/work`` carries the same overmounts, so the union over
    all of them is the pod's set. Both spellings of the mount keys are read, for the reason
    :func:`_spec_containers` gives: the composed dict says ``volumeMounts``/``mountPath``, a
    ``V1Container`` ``volume_mounts``/``mount_path``."""
    found: set[tuple[str, str]] = set()
    for container in _spec_containers(obj):
        for mount in _get(container, "volumeMounts") or _get(container, "volume_mounts") or []:
            name = _get(mount, "name") or ""
            path = _get(mount, "mountPath") or _get(mount, "mount_path")
            if name.startswith(SHARED_REPO_VOLUME_PREFIX) and path:
                found.add((path, name.removeprefix(SHARED_REPO_VOLUME_PREFIX)))
    return frozenset(found)


def start_secret_references(obj: Any) -> frozenset[tuple[str, str | None]]:
    """Each ``(Secret name, key)`` whose value a container of the pod reads only at its start: a
    variable's ``secretKeyRef``, and a Secret volume's file mounted by ``subPath``. The key is
    ``None`` for an ``envFrom``, which reads every key the Secret holds. A Secret volume mounted
    whole is no such reference: the kubelet refreshes it in place.

    Asked of the pod the composer has just built as well as of one read back, so every key is read
    in both spellings, for the reason :func:`_spec_init_containers` gives."""
    secret_volumes = {
        _get(volume, "name"): _get(volume, "secret")
        for volume in _get(obj, "spec", "volumes") or []
    }
    found: set[tuple[str, str | None]] = set()
    for container in _spec_containers(obj):
        for variable in _get(container, "env") or []:
            source = _get(variable, "valueFrom") or _get(variable, "value_from")
            ref = _get(source, "secretKeyRef") or _get(source, "secret_key_ref")
            if ref:
                found.add((_get(ref, "name"), _get(ref, "key")))
        for source in _get(container, "envFrom") or _get(container, "env_from") or []:
            ref = _get(source, "secretRef") or _get(source, "secret_ref")
            if ref:
                found.add((_get(ref, "name"), None))
        for mount in _get(container, "volumeMounts") or _get(container, "volume_mounts") or []:
            sub_path = _get(mount, "subPath") or _get(mount, "sub_path")
            volume = secret_volumes.get(_get(mount, "name"))
            if not sub_path or not volume:
                continue
            name = _get(volume, "secretName") or _get(volume, "secret_name")
            found.update(
                (name, _get(item, "key"))
                for item in _get(volume, "items") or []
                if _get(item, "path") == sub_path
            )
    return frozenset(found)


def _pinned_images(
    obj: Any, catalog_images: dict[str, str], catalog_image_volumes: dict[str, str]
) -> frozenset[DigestPin]:
    """Each container ``catalog_images`` names, and each image volume ``catalog_image_volumes``
    names, whose spec reference is a ``<repository>@sha256:…`` one."""
    carriers = [
        (ImageCarrierKind.container, catalog_images, container, _get(container, "image"))
        for container in _spec_containers(obj)
    ] + [
        (
            ImageCarrierKind.image_volume,
            catalog_image_volumes,
            volume,
            _get(volume, "image", "reference"),
        )
        for volume in _get(obj, "spec", "volumes") or []
    ]
    found: set[DigestPin] = set()
    for kind, catalog, carrier, reference in carriers:
        name = _get(carrier, "name")
        catalog_image = catalog.get(name) if name else None
        _, sep, digest = (reference or "").partition("@")
        if isinstance(catalog_image, str) and sep and digest.startswith("sha256:"):
            found.add(DigestPin(kind, name, catalog_image, digest))
    return frozenset(found)


def live_pod_from_obj(obj: Any) -> LivePod:
    conditions = _get(obj, "status", "conditions") or []
    ready = _get(_condition(obj, "Ready"), "status") == "True"
    unschedulable = any(
        (
            _get(c, "type") == "PodScheduled"
            and _get(c, "status") == "False"
            and _get(c, "reason") == UNSCHEDULABLE_REASON
        )
        for c in conditions
    )
    disruption_reason = _get(_condition(obj, DISRUPTION_TARGET_CONDITION), "reason")
    container_statuses = _get(obj, "status", "container_statuses") or []
    restart_count = sum(int(_get(cs, "restart_count") or 0) for cs in container_statuses)
    restart_reason, restart_exit_code = _restart_reason(obj)
    death_reason, death_exit_code = _death_reason(obj)
    # The composer's annotations (D156, D274), lifted through the same tolerant walk
    # ``live_service_from_obj`` uses for the Service's LoadBalancer ingress — so it reads a
    # ``V1Pod`` model object (production) and a plain dict (``FakeCoreV1``) alike, and a pod with
    # no annotations at all yields None rather than raising.
    annotations = _get(obj, "metadata", "annotations") or {}
    catalog_images = _catalog_images(annotations, CATALOG_IMAGES_ANNOTATION)
    catalog_image_volumes = _catalog_images(annotations, CATALOG_IMAGE_VOLUMES_ANNOTATION)
    waiting_reason, waiting_image = _waiting(obj, catalog_images)
    return LivePod(
        phase=_get(obj, "status", "phase") or "Unknown",
        ready=ready,
        node_name=_get(obj, "spec", "node_name"),
        started_at=_get(obj, "status", "start_time"),
        restart_count=restart_count,
        crash_loop_restarts=_crash_loop_restarts(obj),
        container_restarts=_container_restarts(obj),
        sidecar_terminations=_sidecar_terminations(obj),
        container_memory_limits=_container_memory_limits(obj),
        deleting=_get(obj, "metadata", "deletion_timestamp") is not None,
        pod_ip=_get(obj, "status", "pod_ip"),
        restart_reason=restart_reason,
        restart_exit_code=restart_exit_code,
        death_reason=death_reason,
        death_exit_code=death_exit_code,
        waiting_reason=waiting_reason,
        waiting_image=waiting_image,
        unschedulable=unschedulable,
        disruption_reason=disruption_reason,
        deployment_id=annotations.get(DEPLOYMENT_ID_ANNOTATION),
        overflow_lease=annotations.get(OVERFLOW_LEASE_ANNOTATION),
        start_secrets=start_secret_references(obj),
        secret_checksums=annotations.get(SECRET_CHECKSUMS_ANNOTATION),
        container_names=_container_names(obj),
        shared_repo_mounts=_shared_repo_mounts(obj),
        pinned_images=_pinned_images(obj, catalog_images, catalog_image_volumes),
        uid=_get(obj, "metadata", "uid"),
    )


def pod_liveness_from_obj(obj: Any) -> PodLiveness:
    """Classify a **raw k8s pod object** — a ``V1Pod`` model object in production, a plain dict in
    ``FakeCoreV1`` — or its absence (``None``: a 404, i.e. no pod at all).

    The composition (:func:`live_pod_from_obj` → :func:`pod_liveness`) for a caller that holds a raw
    object and wants **only** the verdict — the imperative ``create_pod``'s already-exists branch,
    which holds a pod *name* rather than an env-id. The watch-thread callers reach the same two
    functions through the confirming read (``pod_alive.pod_snapshot_now`` →
    :func:`pod_liveness`), which keeps the :class:`LivePod` because the failed-pod recorder names
    the pod's own reason. Either way it is this extraction and this one predicate: nobody
    re-derives "is this pod dead" from a raw object of their own — a hand-rolled dict walk would
    pass every test against the fake and misbehave in production against a model object.

    It lives in this module — a leaf that imports nothing from the package but ``constants`` (itself
    import-free) — precisely so ``k8s.py`` can reach it without an import cycle (``pod_alive``
    imports ``K8sClient``)."""
    if obj is None:
        return PodLiveness.absent
    return pod_liveness(live_pod_from_obj(obj))


def live_service_from_obj(obj: Any) -> LiveService:
    ingress = _get(obj, "status", "load_balancer", "ingress") or []
    ips = [_get(entry, "ip") for entry in ingress]
    return LiveService(
        load_balancer_ip=ips[0] if ips else None,
        # A load balancer that assigns hostnames writes an entry with no ``ip``.
        ipv4=next((ip for ip in ips if ip is not None and ip_address(ip).version == 4), None),
    )


class LiveCache:
    """Thread-safe map of env-id → latest pod/service snapshot, keyed independently (a
    stopped env keeps its Service but loses its Pod)."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._pods: dict[str, LivePod] = {}
        self._services: dict[str, LiveService] = {}

    def set_pod(self, env_id: str, pod: LivePod | None) -> None:
        with self._lock:
            if pod is None:
                self._pods.pop(env_id, None)
            else:
                self._pods[env_id] = pod

    def set_service(self, env_id: str, service: LiveService | None) -> None:
        with self._lock:
            if service is None:
                self._services.pop(env_id, None)
            else:
                self._services[env_id] = service

    def replace_pods(self, pods: dict[str, LivePod]) -> None:
        with self._lock:
            self._pods = dict(pods)

    def replace_services(self, services: dict[str, LiveService]) -> None:
        with self._lock:
            self._services = dict(services)

    def get_pod(self, env_id: str) -> LivePod | None:
        with self._lock:
            return self._pods.get(env_id)

    def get_service(self, env_id: str) -> LiveService | None:
        with self._lock:
            return self._services.get(env_id)

    def env_ids(self) -> set[str]:
        with self._lock:
            return set(self._pods) | set(self._services)

    def running_env_ids(self) -> set[str]:
        """Env-ids that currently have a pod (used by the admission gate's running set)."""
        with self._lock:
            return set(self._pods)


class WorkerStatusCache:
    """Thread-safe map of env-id → the last :class:`WorkerStatus` the SSE subscriber pulled
    from the env's worker ``GET /status`` (slice 044).

    A parallel cache to :class:`LiveCache`, mirroring its concurrency model exactly (one
    ``RLock``, ``set``/``get``/``pop``), but fed by a different writer on a different channel:
    the SSE subscriber's ``refresh`` (on connect + on each ``status-changed`` poke) ``set``s the
    pulled status; eviction ``pop``s it on every exit from running-and-reachable (a stopped /
    unreachable env, a failed pull, or a dropped stream). The projection reads it synchronously
    in ``EnvironmentStore.build`` — worker-derived detail (setup/session/tunnel) is present iff
    the entry is present, so a stopped env structurally projects none."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._statuses: dict[str, WorkerStatus] = {}

    def set(self, env_id: str, status: WorkerStatus) -> None:
        with self._lock:
            self._statuses[env_id] = status

    def get(self, env_id: str) -> WorkerStatus | None:
        with self._lock:
            return self._statuses.get(env_id)

    def env_ids(self) -> set[str]:
        """A snapshot of the envs currently holding an entry — i.e. the running-and-reachable set,
        since that is exactly what the subscriber seeds and eviction clears. The ssh host-identity
        pass walks it instead of re-deriving a running set off the store."""
        with self._lock:
            return set(self._statuses)

    def pop(self, env_id: str) -> WorkerStatus | None:
        """Drop the env's entry and hand back what it held — the status the controller last saw,
        which the eviction reads as one atomic step with the drop."""
        with self._lock:
            return self._statuses.pop(env_id, None)
