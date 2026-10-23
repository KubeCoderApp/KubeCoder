"""Per-env ``metadata.json`` on the ZFS share + the recents MRU file (D046).

The env's ZFS folder is the durable home for the small amount of state that can't be
derived from live k8s objects: identity (``envId``/``repo``), ``createdAt``, the
controller-managed desired-op marker (``create|start|stop|delete``) that — together with
live pod/service state — derives ``status`` (status.py), and the two facts the in-memory
``LiveCache`` cannot survive a restart with: the **pod-alive marker** (``podAliveAt``, slice 082) —
*under the current op, this env's pod was observed alive* — and the **last-Ready restart watermark**
(``restartsAtLastReady``, slice 184) — *where this env's pod's containers stood the last time it was
observed Ready, and which pod that was*. The env's *shape* is NOT stored
here; it is read from the on-disk ``.kubecoder/config.yaml`` on every reconstitution
(D045, manifest_reader.py).

Beside the record's own readers sits ONE reader of a file the controller does not own:
:meth:`MetadataStore.read_session_registry` reads the worker's ``state/runtime-state.json``
session registry for an env whose worker cannot answer (slice 217, D099 as narrowed). It is the
env's session list where there is no worker-status cache entry to take it from.

Layout on the share (D122, slice 058 — env folders nest under a per-project ``<slug>/`` dir)::

    <zfs>/<slug>/envs/<hash>/metadata.json
    <zfs>/<slug>/envs/<hash>/work/...          # checkouts (the manifest lives in the primary repo)
    <zfs>/<slug>/envs/<hash>/<service subfolder>/ ...  # capability/service subfolders (StorageMgr)
    <zfs>/<slug>/repos/<repo-slug>/...         # env-shared clones, NOT envs (StorageManager, D122)
    <zfs>/system/recents.json                  # the repo MRU (no ConfigMap — D046/D061)

The shared home lives at ``<zfs>/system/home`` (StorageManager); all system/shared state
sits under ``<zfs>/system/`` (D061). The pool root holds per-project ``<slug>/`` dirs plus
``system/``; a ``<slug>/`` dir carries no ``metadata.json`` of its own, and neither does its
``repos/`` sibling, so enumeration (:meth:`list_env_ids`) walks two levels down to the
``envs/<hash>/metadata.json`` and never mistakes a ``<slug>/`` parent or ``repos/`` for an env.

Writes are atomic (tmp + rename) so a concurrent read never sees a partial file, and every
read-modify-write is serialised **per env** (the recents MRU under its own lock) so two concurrent
mutators cannot lose an update — see :class:`MetadataStore` for the why, and
:meth:`MetadataStore.locked` for the seam a new in-lock mutation composes through. Reads are
deliberately lock-free.

A record that does not validate is **repaired at the read**, not raised
(:meth:`MetadataStore.read` → :meth:`MetadataStore._quarantine`): the corrupt bytes are preserved
beside the record and the env is reseeded as errored, so one poison file degrades to one loud
environment instead of taking out every reader of the share.
"""

from __future__ import annotations

import json
import logging
import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict, ValidationError, model_validator
from pydantic.alias_generators import to_camel

from kubecoder_contracts import EnvIssue, EnvMode, IssueSeverity, RuntimeState, SessionEntry

from . import layout, naming
from .config import SYSTEM_SUBDIR

logger = logging.getLogger(__name__)

METADATA_FILENAME = "metadata.json"
RECENTS_FILENAME = "recents.json"
# The worker's session registry inside its private ``state/`` dir — the worker's file, not the
# controller's record. Read (never written) by :meth:`MetadataStore.read_session_registry`; the
# worker's own name for it is ``session.RegistryPath``.
SESSION_REGISTRY_FILENAME = "runtime-state.json"

# What an unreadable MRU file costs. It is one shared file, so a fault is fleet-wide: every create
# offers an empty recent-repo list, and `record_recent`'s read-modify-write writes over the file
# from the list it read as empty.
UNREADABLE_RECENTS_CONSEQUENCE = (
    "the recent-repo list reads as empty for every caller, and the next recorded repo replaces the "
    "file"
)
RECENTS_LIMIT = 10
# Where a corrupt record's bytes are preserved for inspection — a SIBLING of ``metadata.json``,
# never a rename of it (:meth:`MetadataStore._quarantine`).
QUARANTINE_FILENAME = METADATA_FILENAME + ".corrupt"
# What a reseeded record says a repo it could not read is. It reaches the wire as
# ``Environment.repo``, so it must read as unknown rather than name a repository nobody read.
UNKNOWN_REPO = "unknown/unknown"
# …and the same treatment for a creation time it could not read. The repair's own ``now`` would
# assert that a months-old env was created at the moment it broke, and sort it as the newest env on
# the share (``EnvironmentStore.list``); the epoch reads as the unknown it is.
UNKNOWN_CREATED_AT = datetime(1970, 1, 1, tzinfo=UTC)

# The quarantine's operator-facing copy (D165 — producers own their prose). It NAMES the preserved
# file: that name is the operator's only route to the bytes that broke.
_QUARANTINE_TITLE = "The environment's record was corrupt"
_QUARANTINE_DETAIL = (
    f"KubeCoder could not read this environment's {METADATA_FILENAME}. The corrupt file was kept "
    f"as {QUARANTINE_FILENAME} in the environment's folder and replaced with a minimal record, so "
    "the rest of KubeCoder keeps working. Repair it on the share, or delete the environment."
)


class EnvOp(StrEnum):
    """The desired lifecycle operation the controller last recorded for an env. ``status``
    is a pure function of this marker + live pod/service state (status.py)."""

    create = "create"
    start = "start"
    stop = "stop"
    delete = "delete"


# The ops that bring an env *up* — the only ops under which a pod-alive observation is recorded
# (pod_alive.py) and the only ops a bring-up can be stuck in (stuck_env.py). One definition, shared.
BRINGUP_OPS = {EnvOp.create, EnvOp.start}


class ReadyWatermark(BaseModel):
    """Where an env's pod's containers stood the last time the controller observed that pod READY,
    and **which pod** that was (slice 184).

    A position on its own is not a durable fact about an *env*: k8s starts a replacement pod's
    counters at zero, so subtracting one across a pod replacement measures one pod's history
    against another's — negative on the way, which reads as "not looping" and silences that env.
    So the fact names its subject. ``pod_uid`` is the apiserver's identity for the pod OBJECT
    (``live.LivePod.uid``), which a same-named replacement never inherits, and a reader holding any
    other pod reads this watermark as absent — the same reading as no watermark at all."""

    model_config = ConfigDict(alias_generator=to_camel, populate_by_name=True, extra="ignore")

    pod_uid: str | None  # None only on a hand-built pod object; the apiserver assigns one to each
    restarts: dict[str, int]  # container name → its own restart count, native sidecars included


class EnvMetadata(BaseModel):
    """The durable per-env record (identity + lifecycle), persisted as ``metadata.json``."""

    model_config = ConfigDict(alias_generator=to_camel, populate_by_name=True, extra="ignore")

    env_id: str
    repo: str  # owner/Name — the create reference
    op: EnvOp
    created_at: datetime
    # When the current ``op`` was last recorded — the grace anchor the stuck-env pass measures
    # against (slice 023, D1). Stamped in ``new_metadata`` and refreshed on every ``set_op`` so a
    # legitimate ``/start`` resets the grace window. ``created_at`` is set once and never
    # re-stamped, so it is the wrong anchor for a long-lived env that is later ``/start``ed.
    op_set_at: datetime = None  # type: ignore[assignment]  # the validator fills it from created_at
    # THE STARTUP-ISSUES LIST (slice 103, D165): what the env's LAST ATTEMPT has to say about
    # itself. Cleared at the start of an attempt and appended to during it — an `error` entry
    # when a step fails fatally (clone/compose/apply, and the out-of-band runtime verdicts from
    # stuck_env/departure/upgrade_roll), a `warning` entry for a problem the attempt carried on
    # past.
    # With no live pod to read a Failed phase from, a recorded `error` is what makes status derive
    # `error` and the env be retained for inspection (controller-api.md state machine).
    #
    # It is a LIST, not a single slot: a fatal step can follow an out-of-band verdict with no clear
    # in between (``upgrade_roll._record_failure``, which is explicitly not gated on the absence of
    # an error), and an attempt appends warnings alongside. **No dedup and no cap** — the existing
    # no-error gates (``departure._suspect``, ``stuck_env._is_stuck``) already deliver
    # one-incident-one-message, so a cap would trade a real behaviour (keeping every failure of the
    # current attempt) for a hypothetical one.
    #
    # What makes that safe is that **every async attempt clears the list as its first act** — a
    # bring-up AND a teardown alike (``EnvironmentService``, clear rule 2). The teardown half is
    # load-bearing rather than symmetric-for-its-own-sake: a teardown that cannot finish is
    # re-submitted by the stuck-env pass every tick and an ``op=delete`` env can reach no other
    # clear, so it is the one path where an un-cleared append would grow without bound.
    #
    # An old record's ``lastError`` object migrates into a one-element `error` list on read
    # (:meth:`_migrate_last_error`).
    issues: list[EnvIssue] = []
    # The optional display name (slice 052). None when unset — the env falls back to its ``env_id``
    # everywhere. Given at create (``new_metadata``) or set and cleared via ``set_name``, trimmed
    # and validated by ``rename_service`` either way. An old ``metadata.json`` without the field
    # loads cleanly (``extra="ignore"``).
    name: str | None = None
    # THE MANAGING CLIENT (slice 250): the name of the client whose create call asked to manage this
    # env, in the controller's one spelling of a client name (``auth.normalize_client_name``); None
    # when no client manages it. Set by ``new_metadata`` and by nothing else, so every mutator's
    # read → copy → write keeps it, and the poison-record repair salvages it (``_salvage``). Not
    # checked against the client registry: a revoked client's name stays on what it managed. An old
    # ``metadata.json`` without the field loads as unmanaged.
    managed_by: str | None = None
    # THE POD-ALIVE MARKER (slice 082): *under the current ``op``, the controller has observed this
    # env's pod ALIVE* — present, not terminating, not failed (``live.pod_liveness``). It is
    # evidence of OBSERVATION, not of creation: it is stamped from a live-cache observation on the
    # watch's change hook and on the stuck-env pass (pod_alive.py), so it reaches envs that were
    # already running before this field existed (a controller deploy does not restart env pods).
    # A **timestamp**, not a bool: same field, same write cost, and it records *when* the evidence
    # was taken — which is what makes a later "the pod went away" decision legible in the log.
    # Absent (None) ⇒ no pod has been observed alive under the current op, so a pod-less env is not
    # (yet) evidence of anything having departed.
    #
    # Cleared by ``set_op`` and NOTHING else. Every commanded pod removal (stop/kill/delete, the
    # compensating delete) records its op *first*, so the marker is already gone by the time the pod
    # is; and a create writes a brand-new record (``new_metadata``), unstamped by construction.
    # An old ``metadata.json`` without the field loads as marker-absent (``extra="ignore"``).
    pod_alive_at: datetime | None = None
    # THE LAST-READY RESTART WATERMARK (slice 184): where each container's restart counter stood
    # the last time the controller observed this env's pod READY, and which pod that was
    # (:class:`ReadyWatermark`, off ``live.LivePod``). Recorded from the same two observation
    # points as the marker above, under the same bring-up ops, and confirmed against the apiserver
    # for the same reason (``ready_watermark.py``).
    #
    # It is a durable INPUT to a live verdict, never the verdict itself (D046): k8s keeps only a
    # container's last run, so no snapshot can say how many of a pod's restarts were taken since it
    # stopped serving. This records where the counting starts; the crash-loop delta is re-derived
    # from it on every read. Unlike ``pod_alive_at`` it is not a one-shot transition — a pod that
    # goes Ready, loops, and comes back Ready re-stamps, which is what takes that delta back to
    # zero on recovery.
    #
    # It is NOT cleared by ``set_op``, and that is where it parts company with the marker above: an
    # op change is not a pod change. ``/start`` is the operator's Retry on a diagnosed env, and a
    # Retry against a live pod is a create no-op that leaves that pod and its counters exactly
    # where they are (``k8s.create_pod``) — clearing there would drop the baseline of a pod that
    # goes on looping, and a pod that never reads Ready again can never restore it. What a
    # replacement pod invalidates it by instead is identity: the watermark names its own pod.
    # Absent (None) ⇒ no pod has been observed Ready, so no delta can be taken and the env reads
    # exactly as it did before the field existed; a watermark naming some other pod reads the same
    # way. An old ``metadata.json`` without the field loads as absent (``extra="ignore"``).
    restarts_at_last_ready: ReadyWatermark | None = None
    # THE REPAIR MARKER (slice 063): this record was written by the poison-record repair
    # (:meth:`MetadataStore._quarantine`) — the env's own record did not validate and is preserved
    # beside it as ``metadata.json.corrupt``. What it says is *the fields above are a stand-in, not
    # this environment's own facts*, and that is load-bearing rather than informational: nothing may
    # RE-DRIVE the env off them on its own. The boot upgrade roll deliberately rolls an env in
    # ``error`` whose pod is still alive, so without this marker it would delete a running pod and
    # re-clone a ``repo`` nobody read — and ``start()``'s issue clear would erase the quarantine
    # error on the way, undoing the loud outcome inside the same boot that produced it. It declines
    # a marked record instead (upgrade_roll.py, gate 5).
    #
    # Cleared by ``set_op`` and nothing else: an operator-issued op is the decision the marker was
    # waiting for, and after it the record is the operator's, not the repair's. An old
    # ``metadata.json`` loads as unmarked (``extra="ignore"``).
    quarantined_at: datetime | None = None
    # THE MODE (slice 151, D205), and the refusal that explains it. NOT a marker and NOT a presence
    # test: an env is *declared* ``normal`` or ``recovery``, and ``recovery`` means its pod is the
    # constant floor because the controller refused this env's own ``.kubecoder/config.yaml`` (or
    # could not read the secret catalog). ``recovery_refusal`` is that refusal itself — the YAML
    # parse error, pydantic's per-field messages, a composition refusal, or the catalog fault —
    # which the projection renders as the env's one ``error`` entry so the operator reads it in VS
    # Code rather than in the controller's log.
    #
    # DURABLE, with ONE writer: ``set_mode``, called by ``EnvironmentService._bring_up`` from its
    # own outcome once the pod exists. Nothing else touches it — not ``set_op``, unlike the three
    # markers above — so it survives a stop and every op transition and is left only by a bring-up
    # that composes the env's own manifest successfully. That is what makes the projection a table
    # lookup rather than an inference, and what keeps a merely stopped recovery env from reading as
    # a normal one.
    #
    # A declared mode, not a stored ``error`` entry: a stored error makes :attr:`has_error` true and
    # the env would derive ``error`` with a healthy floor pod running (``status.derive_status``),
    # which is the outcome recovery mode exists to end. An old ``metadata.json`` loads as ``normal``
    # (``extra="ignore"`` plus these defaults), which is what it was.
    mode: EnvMode = EnvMode.normal
    recovery_refusal: str | None = None
    # THE LAST ENV ACTIVITY (slice 243): the newest instant of real use the controller has learned
    # of — what the worker's ``/status`` reports as its ``activity.lastUsedAt``, or the moment the
    # controller let go of a live status that said the env was in use (``notifications.py``). None
    # until one is learned.
    #
    # ONE writer, :meth:`MetadataStore.record_activity`, and it only moves the value forward. No
    # lifecycle op touches it — not ``set_op``, unlike the markers above — so a stop, a start and a
    # pod restart all leave it where real use put it: a restart is not use. An old
    # ``metadata.json`` loads as None (``extra="ignore"``), which is what it was.
    last_env_activity: datetime | None = None

    @property
    def op_instance(self) -> tuple[EnvOp, datetime]:
        """The identity of the op this record is *currently* running — not just **which** op it is,
        but **which recording of it** (slice 082).

        ``set_op`` is the sole writer of both halves and refreshes ``op_set_at`` on every call, so a
        re-recorded op — ``/stop`` → ``/start``, or a ``/start`` on an already-starting env — yields
        a different instance even though the *value* is ``start`` again. And because ``set_op`` runs
        under the env lock and writes the file before returning, two successive recordings cannot
        share a timestamp.

        It exists because both slice-082 writers decide **outside** the lock (each takes a k8s
        confirming read, which must not be held across the store lock) and write **inside** it. The
        in-lock re-check compares this instance, so evidence gathered under one op can never be
        written back under another: the pod-alive stamp declines a marker whose pod belongs to a
        superseded bring-up (``pod_alive.py``), and the departure detector declines a "the pod is
        gone" verdict about a pod the operator has already Retried past (``departure.py``). Checking
        the op's *value* alone is atomic on the value but check-then-act on the identity — exactly
        the substitution the slice's atomicity precondition forbids."""
        return (self.op, self.op_set_at)

    @property
    def latest_error(self) -> EnvIssue | None:
        """The **most recently appended** ``error``-severity entry, or ``None``.

        List order is append order (:meth:`MetadataStore.append_issue` only ever appends), so the
        last matching entry is the newest one — and **newest wins** is what preserves today's
        observable behaviour now that recording an error is an append rather than an overwrite
        (slice 103). Two paths reach a second entry with no clear in between —
        ``EnvironmentService._teardown``'s failure handler (an env already in ``error``, then
        Deleted, then failing teardown) and ``UpgradeRollService._record_failure`` (explicitly not
        gated on the absence of an error) — and in both, the *later* failure is the one the
        operator's card must explain, exactly as the old overwrite left it."""
        return next(
            (issue for issue in reversed(self.issues) if issue.severity is IssueSeverity.error),
            None,
        )

    @property
    def has_error(self) -> bool:
        """**The** predicate for *"has this env recorded a failure"* — one definition, every gate.

        Deliberately NOT ``bool(self.issues)``: warnings can be stored (the chown warnings, the
        tunnel-slot degrade), so *"the list is non-empty"* is a different question, and answering it
        here would silently change every gate that asks this one — a warning-only env would stop
        being flagged by the stuck detector, would lose its curated bring-up rider, and would derive
        ``error``.
        Every reader of the stored list that means *failure* resolves through this property."""
        return self.latest_error is not None

    @model_validator(mode="before")
    @classmethod
    def _migrate_last_error(cls, data: Any) -> Any:
        """Convert a pre-slice-103 ``lastError`` object into a one-element ``issues`` list.

        The record has no schema marker, so presence of the legacy key is the only discriminator.
        It must run in ``before`` mode on the RAW record: this model is ``extra="ignore"``, so by
        the time any ``after`` validator runs the unknown key is already gone — an env sitting in
        ``error`` across the deploy would read back with ``issues == []`` and quietly derive a
        non-error status, losing its explanation. (That is why the file's other validator,
        :meth:`_default_op_set_at`, is not the model for this one: it backfills an *absent* field,
        which ``extra="ignore"`` does not interfere with.)

        The legacy blob is read as a plain mapping, never parsed as the old ``ErrorInfo`` model —
        that model is being retired, and it is ``extra="forbid"``, so an unknown nested key would
        raise instead of degrading. Its ``type`` is dropped: ``EnvIssue`` has no counterpart, and
        only ``validation_error`` and ``internal`` ever reached it.

        **Self-retiring.** Every mutator rewrites the whole record, so the first write after the
        deploy erases the legacy key for good — a reconcile that tolerates the old shape until it
        is re-written (``docs/conventions/change-discipline.md``), not a standing dual-shape
        adapter."""
        if not isinstance(data, dict):
            return data  # a model instance being re-validated — nothing raw to migrate
        legacy = data.get("lastError")
        if legacy is None or data.get("issues") is not None:
            # No legacy error, or already migrated/written in the new shape — pass through
            # untouched. A record carrying `issues` is never re-converted: the `issues` clause is
            # what decides that for the one record shape that carries BOTH keys.
            return data
        if not isinstance(legacy, dict):
            # A malformed record (this controller is the only writer, so: hand-edited or
            # truncated). Say so, rather than letting ``legacy.get`` raise an AttributeError from
            # inside pydantic — this message is what the quarantine log prints when the record is
            # repaired, and an AttributeError would name nothing.
            raise ValueError(
                f"metadata.json: 'lastError' must be an object, got {type(legacy).__name__}"
            )
        migrated = dict(data)
        migrated["issues"] = [
            {
                "severity": IssueSeverity.error,
                "title": legacy.get("title"),
                "detail": legacy.get("detail"),
                "time": legacy.get("time"),
            }
        ]
        return migrated

    @model_validator(mode="after")
    def _default_op_set_at(self) -> EnvMetadata:
        # Pre-slice-023 ``metadata.json`` files carry no ``opSetAt`` (``extra="ignore"`` drops
        # unknowns and absent fields default to None here); fall back to ``created_at`` so they
        # validate cleanly. Those envs are healthy / have pods, so the stuck-env pass never fires
        # on them and the fallback is never load-bearing (D1).
        if self.op_set_at is None:
            object.__setattr__(self, "op_set_at", self.created_at)
        return self

    @model_validator(mode="after")
    def _mode_carries_its_refusal(self) -> EnvMetadata:
        # The mode and the refusal are ONE fact, written by ONE call (``set_mode``), so a record
        # carrying half of it is corrupt rather than a state the controller can render: the
        # projection reads the refusal straight off a ``recovery`` record and would otherwise put
        # the literal ``None`` in front of the operator as the reason their environment was refused.
        # A record that fails this is repaired like any other malformed one (``read``).
        if (self.mode is EnvMode.recovery) != (self.recovery_refusal is not None):
            raise ValueError(
                "metadata.json: 'mode' and 'recoveryRefusal' are written together — "
                f"got mode={self.mode.value} with "
                f"recoveryRefusal={'set' if self.recovery_refusal is not None else 'unset'}"
            )
        return self


class MetadataStore:
    """Reads/writes per-env ``metadata.json`` and the recents MRU on the mounted ZFS share.

    **Mutations are serialised per env.** Every mutator is a read-modify-write — ``read()`` →
    ``model_copy(update=…)`` → atomic write — and ``model_copy`` carries the writer's *whole*
    snapshot of the record. The tmp+rename write makes each *write* atomic; it does NOT serialise
    the *pair*, so two mutators that interleave lose an update: an ``append_issue`` from a bring-up
    pool thread that read before a concurrent ``set_op(stop)`` landed writes the old op straight
    back, and the env then never derives ``stopped``. Five kinds of thread mutate this store — the
    API thread (``set_op`` / ``clear_issues`` / ``set_name``), the bring-up pool threads
    (``append_issue`` / ``clear_issues`` / ``clear_error_issues``), the stuck-env thread
    (``append_issue``), the watch thread (the pod-alive marker and the last-Ready restart
    watermark) and the notification subscribers' worker threads (``record_activity``) — so each
    read-modify-write is held under the env's own lock and is one indivisible unit against that
    record. The lock is **per env** (an ``EnvGate``-style
    registry: the registry lock guards only find-or-create, never the work), so one env's file IO
    never serialises another's, and it is held across the store's own file IO and nothing else —
    never a k8s call and never a reconcile (the §6.6 lock-ordering rule, ``env_gate.py``). The one
    thing that DOES run under it besides that IO is the quarantine's announcement
    (:meth:`_quarantine`): every mutator takes its read *inside* its own hold, so a repair reached
    from there announces with the env lock still held. That stays acyclic because the listener
    reconciles nothing and takes no reconciler lock.

    The one thing that may be *read* under it is a **leaf** in-memory query — one that takes no
    further lock and does no IO. The departure detector re-checks the gate's ``job_epoch`` inside
    this lock (slice 082), and the gate's short lock is held across nothing at all, so store → gate
    cannot cycle. §6.6 bans the *other* direction (a store write under the gate's lock); it is
    untouched.

    The lock is **re-entrant** because the mutators write through the public :meth:`write`, which
    takes the same lock: a blind whole-record write (the create path) has to serialise against a
    concurrent mutator too, or the create-vs-mutate pair would leak the same lost update back in.

    **Reads stay lock-free** — and the reason is structural, not just performance. The tmp+rename
    write already guarantees a reader sees a complete file, and ``ChangeReconciler.reconcile`` takes
    its whole derive *while holding its own lock* (``change_reconciler.py``), so locking the read
    path introduces a reconciler-lock → store-lock ordering edge. The quarantine branch of
    :meth:`read` takes that edge knowingly and is the ONE read that does; it stays acyclic because
    the edge runs one way only — no holder of this lock reconciles, and no mutator here calls into
    the reconciler. The happy path must stay lock-free: closing the edge on every read would put
    the whole reconcile behind it.

    The scope is **in-process**: the controller is a single replica whose other coordination is
    in-memory too (the ``LiveCache``, the ``EnvGate``), so an in-process lock covers every writer.
    A second replica would need file locking on the share — out of scope, and not built.
    """

    def __init__(self, zfs_root: Path) -> None:
        self._root = zfs_root
        # The per-env lock registry (the EnvGate pattern, env_gate.py): ``_registry_lock`` guards
        # ONLY the find-or-create; the per-env lock is taken after it is released, so one env's
        # write never queues behind another env's. Entries are never pruned — an env-id is unique
        # and an entry is one lock object, so a deleted env leaves nothing that grows.
        self._registry_lock = threading.Lock()
        self._env_locks: dict[str, threading.RLock] = {}
        # The recents MRU is a read-modify-write on ONE shared file, so it gets its own single
        # lock — not an env lock (the file belongs to no env).
        self._recents_lock = threading.Lock()
        # Called with an env-id after a poison record has been repaired (:meth:`_quarantine`).
        # The composition roots wire it to the reconciler's lock-free error emit; the repair is
        # what makes the fault loud, because the startup baseline that most often meets one is
        # emit-free by design. A store built without an event plane leaves the default.
        self.on_quarantine: Callable[[str], None] = _ignore_quarantine

    @property
    def root(self) -> Path:
        return self._root

    @contextmanager
    def locked(self, env_id: str) -> Iterator[None]:
        """Hold the env's mutation lock for a whole read-modify-write.

        Every mutator below runs under it. It is also the seam for a **new** in-lock mutation whose
        check must happen inside the serialisation (read the record, check it, write — as one
        unit): ``with store.locked(env_id): …``. Re-entrant, so code holding it can write through
        :meth:`write`. Hold it across the store's own file IO and nothing else."""
        with self._registry_lock:
            lock = self._env_locks.get(env_id)
            if lock is None:
                lock = threading.RLock()
                self._env_locks[env_id] = lock
        with lock:
            yield

    # --- env folders -------------------------------------------------------------------

    def env_dir(self, env_id: str) -> Path:
        return self._root / layout.env_rel_path(env_id)

    def metadata_path(self, env_id: str) -> Path:
        return self.env_dir(env_id) / METADATA_FILENAME

    def session_registry_path(self, env_id: str) -> Path:
        """The worker's ``state/runtime-state.json`` for this env — a file the controller reads
        and never writes. Derived through the same ``layout``/``STATE_DIRNAME`` pair
        :class:`~kubecoder_controller.storage.StorageManager` provisions the dir with, so the dir
        the controller creates and the file it reads cannot drift (CT-20)."""
        return self.env_dir(env_id) / layout.STATE_DIRNAME / SESSION_REGISTRY_FILENAME

    def list_env_ids(self) -> list[str]:
        """Env-ids of every nested env folder ``<slug>/envs/<hash>`` that holds a ``metadata.json``
        (D122). Walks two levels: each non-``system`` pool-root ``<slug>/`` dir with an ``envs/``
        child, then each ``envs/<hash>`` dir carrying ``metadata.json`` → ``<slug>-<hash>``. A
        ``<slug>/`` without ``envs/``, the ``repos/`` sibling, and ``system/`` are all skipped."""
        if not self._root.is_dir():
            return []
        ids: list[str] = []
        for project in self._root.iterdir():
            if not project.is_dir() or project.name == SYSTEM_SUBDIR:
                continue
            envs_root = project / layout.ENVS_SUBDIR
            if not envs_root.is_dir():
                continue  # a <slug> without envs/ (e.g. only repos/) is not an env home
            for env in envs_root.iterdir():
                if env.is_dir() and (env / METADATA_FILENAME).is_file():
                    ids.append(f"{project.name}-{env.name}")
        return sorted(ids)

    def orphan_env_dirs(self) -> list[Path]:
        """Nested env dirs ``<slug>/envs/<hash>`` that carry **no** ``metadata.json`` — the inverse
        of :meth:`list_env_ids` at the env-leaf level. NEVER a ``<slug>/`` parent or a ``repos/``
        sibling (a project resource must never be reaped, Q1). The candidate set for the
        orphan-folder sweep (slice 062, D131): a remnant left by a teardown interrupted after
        ``metadata.json`` was removed. ``system/`` and an ``envs/``-less ``<slug>`` are excluded."""
        if not self._root.is_dir():
            return []
        orphans: list[Path] = []
        for project in sorted(self._root.iterdir()):
            if not project.is_dir() or project.name == SYSTEM_SUBDIR:
                continue
            envs_root = project / layout.ENVS_SUBDIR
            if not envs_root.is_dir():
                continue
            for env in sorted(envs_root.iterdir()):
                if env.is_dir() and not (env / METADATA_FILENAME).is_file():
                    orphans.append(env)
        return orphans

    def read(self, env_id: str) -> EnvMetadata | None:
        """The env's durable record, or ``None`` when there is none to read.

        Lock-free by design — the tmp+rename write means a reader always sees a complete file,
        and ``ChangeReconciler.reconcile`` calls this while holding its own lock, so taking the env
        lock here would create a reconciler-lock → store-lock ordering edge (class docstring).

        A record whose bytes were read but do not validate is REPAIRED rather than raised
        (:meth:`_quarantine`) — the one branch that takes the env lock. Every reader of a record
        resolves through here (the projection, the dead-weight index build ahead of it, the
        startup baseline, the admission count), which is why the repair lives at this seam and not
        at any one of them."""
        # A malformed env-id (no ``<slug>-<hash>`` split) can never name a real env, so it is
        # not-found rather than a 500 at the layout derivation (a bogus GET stays a clean 404).
        if not naming.is_valid_env_id(env_id):
            return None
        raw = self._read_bytes(env_id)
        if raw is None:
            return None
        try:
            return EnvMetadata.model_validate_json(raw)
        except ValidationError:
            return self._quarantine(env_id)

    def _read_bytes(self, env_id: str) -> bytes | None:
        """The record's raw bytes; ``None`` when the file is absent **or** unreadable.

        Absent and unreadable are deliberately ONE answer. An OS-level read failure is not the
        corruption fault: it is usually transient and self-healing, and its most concrete case is a
        teardown removing the env folder under a concurrent projection — an existence check would
        not be atomic with the read, so a deleted env surfaces here as an error just as readily as
        an absent file. Quarantining or reseeding on it would resurrect that env. It is loud in the
        log and silent to Telegram; only bytes that were read successfully may quarantine."""
        path = self.metadata_path(env_id)
        try:
            return path.read_bytes()
        except FileNotFoundError:
            return None
        except OSError:
            logger.error(
                "env %s: %s could not be read; treating it as absent",
                env_id,
                METADATA_FILENAME,
                exc_info=True,
            )
            return None

    def _quarantine(self, env_id: str) -> EnvMetadata | None:
        """Preserve a corrupt record beside itself, reseed the env as errored, announce it.

        Runs under the env lock (re-entrant, so a mutator already holding it writes straight
        through) and re-reads inside it, so two readers meeting the same poison record quarantine
        ONCE and the loser simply reads back the reseed.

        ``metadata.json`` is never vacated, not even briefly: the corrupt bytes are copied to a
        sibling name and the reseed lands as an atomic replace. ``list_env_ids`` and
        ``orphan_env_dirs`` key on the file existing and take no lock at all, so a window with the
        path empty would drop the env out of ``list``, the capacity view and the admission count,
        and offer it to the orphan-folder sweep as a remnant.

        The repair's own writes are guarded exactly like the read: a share that is momentarily not
        writable leaves the record reading as **absent** rather than raising into the startup
        baseline — a poison record whose repair raises would crash-loop the controller just as the
        unguarded parse did. The reseed is written straight to the path and NEVER through
        :meth:`write`, whose ``mkdir`` would recreate an env folder a concurrent teardown had just
        removed; the repair creates no directory, so a teardown that has *finished* removing the
        folder cannot be undone by it.

        That is the whole of the guarantee — it is NOT unconditional. ``Storage.remove_env``
        unlinks ``metadata.json`` **before** ``rmdir`` on purpose (D131), and in that window the
        parent still exists, so a reseed landing there writes the record back: the deleted env
        returns as ``unknown/unknown`` with ``op=create``, the teardown's ``rmdir`` then fails
        ``ENOTEMPTY``, and neither delete-resume (``op != delete``) nor the orphan sweep
        (``metadata.json`` present again) reclaims it. Nothing excludes that interleave today —
        ``remove_env`` takes no env lock — and closing it is a lock-ordering change slice 063 did
        not make; it is carded for the operator, not fixed here.

        The listener is what makes the fault loud — the startup baseline seeds ``error`` for the
        repaired env without emitting, so nothing downstream ever would. It fires after this
        method's own hold, but not outside every lock: every mutator reads *inside* its own
        ``locked(env_id)`` hold, so a repair reached from there announces with that lock still held
        (class docstring). It projects, so it can also reach a SECOND env's lock (a sibling record
        that is also poison) while an outer holder still owns this one's. Neither can cycle: the
        listener reconciles nothing and takes no reconciler lock, and the reseed is written before
        it runs, so a thread only ever waits on the lock of a record that is *still* corrupt — and
        that lock is held by a thread inside its own repair, which is file IO and waits on
        nothing."""
        with self.locked(env_id):
            raw = self._read_bytes(env_id)
            if raw is None:
                return None  # torn down while this reader queued for the lock
            try:
                return EnvMetadata.model_validate_json(raw)  # another reader repaired it first
            except ValidationError as exc:
                logger.error(
                    "env %s: %s is corrupt (%s); preserving it as %s and reseeding the env as "
                    "errored",
                    env_id,
                    METADATA_FILENAME,
                    exc,
                    QUARANTINE_FILENAME,
                )
            reseeded = _reseed(env_id, raw)
            try:
                (self.env_dir(env_id) / QUARANTINE_FILENAME).write_bytes(raw)
                _atomic_write(self.metadata_path(env_id), _record_json(reseeded))
            except OSError:
                logger.error(
                    "env %s: %s is corrupt and the repair could not be written; treating the "
                    "record as absent",
                    env_id,
                    METADATA_FILENAME,
                    exc_info=True,
                )
                return None
        self.on_quarantine(env_id)
        return reseeded

    def read_session_registry(self, env_id: str) -> list[SessionEntry]:
        """The worker's own session registry rows for this env — what its next boot restores.

        The controller's answer for an env whose worker cannot answer for itself (slice 217).
        While the env holds a worker-status cache entry that entry is authoritative and this file
        is not read at all (``EnvironmentStore.sessions``), so this is the no-entry branch and
        nothing else. It carries **tmux rows only** — a headless session is an in-memory
        reservation the worker never persists — which is why a stopped env's list stops promising
        headless rows by identity rather than by a filter.

        Lock-free like :meth:`read`, and for the same reason: the worker writes tmp + rename on
        one filesystem, so a reader either sees the whole previous file or the whole new one. The
        env lock would be wrong here anyway — this file is not under it, and the call sits inside
        ``ChangeReconciler.reconcile``'s own hold.

        **Forgiving, and never repaired.** Absent (a fresh env, a reset one, one whose worker has
        not written yet), unreadable, or not valid ``RuntimeState`` all answer an empty list; the
        last two are logged. There is no quarantine and no rewrite: the worker is the file's sole
        writer and its next write retires the damage, and the controller must not touch a record
        it does not own (D099 as narrowed)."""
        if not naming.is_valid_env_id(env_id):
            return []
        path = self.session_registry_path(env_id)
        try:
            raw = path.read_bytes()
        except FileNotFoundError:
            return []
        except OSError:
            logger.warning(
                "env %s: %s could not be read; reporting no sessions",
                env_id,
                SESSION_REGISTRY_FILENAME,
                exc_info=True,
            )
            return []
        try:
            return list(RuntimeState.model_validate_json(raw).sessions)
        except ValidationError:
            logger.warning(
                "env %s: %s does not validate; reporting no sessions",
                env_id,
                SESSION_REGISTRY_FILENAME,
                exc_info=True,
            )
            return []

    def write(self, meta: EnvMetadata) -> None:
        """Blind whole-record write (the create path — and every mutator's write half). Takes the
        env lock so a create-path write cannot interleave with a mutator's read-modify-write; the
        lock is re-entrant, so a mutator already holding it writes straight through."""
        with self.locked(meta.env_id):
            path = self.metadata_path(meta.env_id)
            path.parent.mkdir(parents=True, exist_ok=True)
            _atomic_write(path, _record_json(meta))

    def set_op(self, env_id: str, op: EnvOp) -> EnvMetadata:
        """Record a new desired op — and, with it, **clear the pod-alive marker**.

        The marker means "under the *current* op, the pod was observed alive", so a new op
        invalidates it by definition: this is the marker's ONE clearer (slice 082). It is what makes
        every commanded pod removal structurally quiet — stop/kill/delete all record their op before
        touching the pod, so the env carries no evidence by the time the pod goes away.

        The last-Ready restart watermark does NOT go with it (slice 184): it is a fact about a
        POD, and an op change is not a pod change — ``/start`` against a live pod removes nothing.
        It names the pod it was taken from instead (:class:`ReadyWatermark`).

        It is also the ONE clearer of the quarantine marker (slice 063), for the same reason from
        the other side: that marker says the record is the repair's stand-in and no automatic pass
        may re-drive the env off it, and recording an op is exactly the operator decision it was
        waiting for. Every automatic re-drive declines a marked record before it gets here: the
        boot upgrade roll on its gate 5, and the stuck-env pass's bring-back on the stand-in's own
        recorded error and absent pod-alive marker, either of which excludes it.

        It does **not** touch the mode (slice 151, R2). The mode is not a statement about the
        current op's pod — it is the environment's declared state — so an operator recording a stop
        must not quietly take an env out of recovery. Only a bring-up writes it
        (:meth:`set_mode`)."""
        with self.locked(env_id):
            meta = self.read(env_id)
            if meta is None:
                raise KeyError(env_id)
            # Refresh ``op_set_at`` alongside the op so a legitimate ``/start`` (or any op change)
            # resets the stuck-env grace window (D1).
            updated = meta.model_copy(
                update={
                    "op": op,
                    "op_set_at": datetime.now(UTC),
                    "pod_alive_at": None,
                    "quarantined_at": None,
                }
            )
            self.write(updated)
            return updated

    def append_issue(self, env_id: str, issue: EnvIssue) -> EnvMetadata:
        """Append one entry to the env's startup-issues list — an **append**, never an overwrite.

        Takes an issue of **either severity**: an ``error`` (a step that failed the attempt, or an
        out-of-band runtime verdict) or a ``warning`` (a problem the attempt carried on past — the
        chown warnings and the tunnel-slot degrade file onto exactly this seam). The store does not
        care which; severity is what the readers gate on (:attr:`EnvMetadata.has_error`) and what
        the on-success clear scopes by (:meth:`clear_error_issues`).

        Under the env lock, like every other mutator: an append is a read-modify-write, so two
        concurrent recorders would otherwise lose one of the two entries."""
        with self.locked(env_id):
            meta = self.read(env_id)
            if meta is None:
                raise KeyError(env_id)
            updated = meta.model_copy(update={"issues": [*meta.issues, issue]})
            self.write(updated)
            return updated

    def clear_issues(self, env_id: str) -> EnvMetadata:
        """Drop **every** entry — the list describes one bring-up attempt, so a new attempt starts
        it empty. Called at the entry points (``/start``, ``/reset``) and again at the top of the
        bring-up's own execution, which is what erases anything recorded while it was still queued
        (``EnvironmentService._bring_up``)."""
        with self.locked(env_id):
            meta = self.read(env_id)
            if meta is None:
                raise KeyError(env_id)
            updated = meta.model_copy(update={"issues": []})
            self.write(updated)
            return updated

    def clear_error_issues(self, env_id: str) -> EnvMetadata:
        """Drop only the ``error``-severity entries; **warnings survive**.

        The on-success and commanded-stop clear (``EnvironmentService``, clear rules 3 and 4), and
        the severity scoping is a **decision, not an oversight**: a successful attempt proves no
        error is current (a fatal problem fails the attempt, so an error still present at success is
        necessarily a stale out-of-band one), while a warning the attempt itself recorded is exactly
        what the operator must still be told about a green environment. Tidying this back into an
        unconditional clear silently destroys the warnings a successful attempt files about itself —
        the whole reason this list exists."""
        with self.locked(env_id):
            meta = self.read(env_id)
            if meta is None:
                raise KeyError(env_id)
            kept = [issue for issue in meta.issues if issue.severity is not IssueSeverity.error]
            updated = meta.model_copy(update={"issues": kept})
            self.write(updated)
            return updated

    def set_mode(self, env_id: str, mode: EnvMode, refusal: str | None) -> EnvMetadata:
        """Declare the env's mode (slice 151, R2) — the ONE writer of :attr:`EnvMetadata.mode`.

        Called by ``EnvironmentService._bring_up`` from that attempt's own outcome, once the pod it
        describes exists: composed from the env's manifest → ``normal`` with no refusal, refused →
        ``recovery`` carrying the refusal. Both halves are written every time, so a bring-up that
        succeeds takes an env out of recovery by the same call that put it in.

        Nothing else writes it — ``set_op`` deliberately does not — which is what makes the mode
        survive a stop and every op transition."""
        with self.locked(env_id):
            meta = self.read(env_id)
            if meta is None:
                raise KeyError(env_id)
            updated = meta.model_copy(update={"mode": mode, "recovery_refusal": refusal})
            self.write(updated)
            return updated

    def record_activity(self, env_id: str, at: datetime) -> bool:
        """Fold ``at`` into the env's :attr:`EnvMetadata.last_env_activity` — the ONE writer of it
        (slice 243). Forward only, and written only when it moves; answers whether it moved.

        A missing record takes nothing, and neither does one recorded ``op=delete``: the teardown's
        ``Storage.remove_env`` unlinks ``metadata.json`` without this lock, and only after
        ``set_op(delete)`` has landed under it. Declining that op inside the lock is what keeps
        this write from putting back the record of an env being torn down."""
        with self.locked(env_id):
            meta = self.read(env_id)
            if meta is None or meta.op is EnvOp.delete:
                return False
            if meta.last_env_activity is not None and meta.last_env_activity >= at:
                return False
            self.write(meta.model_copy(update={"last_env_activity": at}))
            return True

    def set_name(self, env_id: str, name: str | None) -> EnvMetadata:
        """Set (``name``) or clear (``None``) the env's display name (slice 052). Stores exactly
        what it is handed — the caller passes the already-trimmed value for a set and ``None`` for a
        clear, never an empty string. Does not touch ``op``/``op_set_at``."""
        with self.locked(env_id):
            meta = self.read(env_id)
            if meta is None:
                raise KeyError(env_id)
            updated = meta.model_copy(update={"name": name})
            self.write(updated)
            return updated

    # --- recents MRU -------------------------------------------------------------------

    def _recents_path(self) -> Path:
        return self._root / SYSTEM_SUBDIR / RECENTS_FILENAME

    def recents(self) -> list[str]:
        """The MRU. Empty for an **absent** file — nothing has been created on this share yet, and
        silent — and empty-and-logged when the file is there and no list came out of it, because
        that is a fault and ``record_recent``'s next read-modify-write writes over it."""
        path = self._recents_path()
        if not path.is_file():
            return []
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError, UnicodeDecodeError):
            logger.error(
                "%s is present and could not be read: %s",
                path,
                UNREADABLE_RECENTS_CONSEQUENCE,
                exc_info=True,
            )
            return []
        items = data.get("repos") if isinstance(data, dict) else None
        if not isinstance(items, list):
            logger.error("%s holds no repo list: %s", path, UNREADABLE_RECENTS_CONSEQUENCE)
            return []
        return [str(item) for item in items]

    def record_recent(self, repo: str) -> None:
        """Push ``repo`` to the front of the MRU (deduped, capped at 10). Under the recents lock:
        this is a read-modify-write on one shared file, so two concurrent creates would otherwise
        lose an MRU entry — cosmetic in effect, identical in kind to the per-env lost update."""
        with self._recents_lock:
            current = [r for r in self.recents() if r != repo]
            current.insert(0, repo)
            path = self._recents_path()
            path.parent.mkdir(parents=True, exist_ok=True)
            _atomic_write(path, json.dumps({"repos": current[:RECENTS_LIMIT]}, indent=2) + "\n")


def new_metadata(
    env_id: str,
    repo: str,
    op: EnvOp = EnvOp.create,
    *,
    managed_by: str | None = None,
    name: str | None = None,
) -> EnvMetadata:
    now = datetime.now(UTC)
    return EnvMetadata(
        env_id=env_id,
        repo=repo,
        op=op,
        created_at=now,
        op_set_at=now,
        managed_by=managed_by,
        name=name,
    )


def _ignore_quarantine(_env_id: str) -> None:
    """The default :attr:`MetadataStore.on_quarantine`."""


def _reseed(env_id: str, corrupt: bytes) -> EnvMetadata:
    """The minimal record that replaces a corrupt one: this env, errored, explaining itself.

    ``op`` is ALWAYS ``create`` and is never salvaged — ``derive_status`` branches on
    ``stop``/``delete`` *ahead* of the recorded-error short-circuit (status.py), so a salvaged
    ``stop`` would derive ``stopping``/``stopped`` and hide the very fault the reseed exists to
    surface. ``env_id`` comes from the path, which is authoritative.

    Identity is salvaged where the corrupt bytes still carry it — a hand-edited or partially
    written record usually does — and reads as unknown where they do not: neither the repo nor the
    creation time may come back as a plausible value the repair invented.

    ``quarantined_at`` marks the whole record as the stand-in it is, which is what keeps the boot
    upgrade roll from re-driving the env off these fields (``EnvMetadata.quarantined_at``)."""
    salvaged = _salvage(corrupt)
    now = datetime.now(UTC)
    return EnvMetadata(
        env_id=env_id,
        repo=salvaged.get("repo") or UNKNOWN_REPO,
        op=EnvOp.create,
        created_at=salvaged.get("created_at") or UNKNOWN_CREATED_AT,
        op_set_at=now,
        name=salvaged.get("name"),
        managed_by=salvaged.get("managed_by"),
        quarantined_at=now,
        issues=[
            EnvIssue(
                severity=IssueSeverity.error,
                title=_QUARANTINE_TITLE,
                detail=_QUARANTINE_DETAIL,
                time=now,
            )
        ],
    )


def _salvage(corrupt: bytes) -> dict[str, Any]:
    """What a corrupt record still says about its own identity: ``repo``, ``created_at``, the
    operator's display ``name`` and the managing client.

    A record that fails validation often still parses as JSON — one hand-edited field, one bad
    enum, a truncated tail — and where it does, what it says beats what the repair would invent.
    Bytes that do not parse, or do not carry a field in the shape the model wants, salvage nothing:
    a plausible-looking wrong value is worse than an admitted-unknown one, and ``repo`` in
    particular must never name a repository nobody read."""
    try:
        data = json.loads(corrupt)
    except ValueError:
        return {}
    if not isinstance(data, dict):
        return {}
    salvaged: dict[str, Any] = {}
    repo = data.get("repo")
    if isinstance(repo, str) and repo:
        salvaged["repo"] = repo
    # The display name is salvaged under the same condition as the repo: dropping it would revert a
    # renamed env's card to its env-id label on top of the corruption it is already reporting.
    name = data.get("name")
    if isinstance(name, str) and name:
        salvaged["name"] = name
    # So is the managing client: dropping it would put a client's env back in the operator's list.
    managed_by = data.get("managedBy")
    if isinstance(managed_by, str) and managed_by:
        salvaged["managed_by"] = managed_by
    created_at = data.get("createdAt")
    if isinstance(created_at, str):
        try:
            parsed = datetime.fromisoformat(created_at)
        except ValueError:
            return salvaged
        # Every record this store writes is tz-aware, and the projection compares ``created_at``
        # against the live pod's aware ``started_at`` — a naive salvage would TypeError there.
        if parsed.tzinfo is not None:
            salvaged["created_at"] = parsed
    return salvaged


def _record_json(meta: EnvMetadata) -> str:
    """The on-disk text of one record — the one place its serialisation shape is decided, so the
    repair's direct write (:meth:`MetadataStore._quarantine`) and :meth:`MetadataStore.write`
    cannot drift apart."""
    return meta.model_dump_json(by_alias=True, indent=2) + "\n"


def _atomic_write(path: Path, text: str) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    tmp.replace(path)
