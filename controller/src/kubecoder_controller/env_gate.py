"""The per-env lifecycle gate — serializes the synchronous lifecycle ops against the async
bring-up/teardown pool (slice 062, D127).

Every mutating lifecycle operation is split (``environment_service.py``): a synchronous
validate + record half on the API thread, and an async bring-up/teardown half on a shared
``ThreadPoolExecutor``. Nothing keys the pool work to an env-id, so two jobs for one env can
land on two pool threads and race the synchronous half. The gate is the ordering primitive
between the two halves (Option D of ``design_lifecycle_serialization.md``):

- a per-env **generation** counter — cooperative cancellation. create/start/reset capture the
  generation at *submit* time; stop/kill/delete bump it (``supersede``); a bring-up applies /
  creates only while its captured generation is still current (checked at its safe points).
- a short per-env **critical-section lock** — makes the in-memory generation compare/bump
  atomic. It guards ONLY that; per the §6.6 lock-ordering rule it is NEVER held across a
  ``MetadataStore`` write, a ``reconcile``, a ``delete_pod``, or any k8s/IO.
- a single per-env **job slot** — a mutex held for a whole async job so at most one bring-up
  OR teardown runs per env (I2). Unlike the short lock it is *meant* to be held across slow
  work, so §6.6 does not apply to it; stop/kill never touch it (I4 — they never wait on the
  pool, preserving the D111 escape hatch).
- a per-env **outstanding-job count** — bumped at *submit* on the API thread, dropped when the
  job releases the slot, so an env with nothing queued and nothing running reads
  :meth:`quiescent`. That is what an ① ``wait=ready|settled`` anchors on (slice 216,
  ``env_wait.py``): a wait on an op route must never be satisfied by state that predates the
  bring-up its own call scheduled. The last drop fires ``on_settled`` — the waiter's wake, since
  a job whose final projection published *while it still held the slot* would otherwise leave a
  satisfied predicate unanswered until the caller's budget expired.
- a per-env **file-op count** (slice 245) — the env file surface's writes and deletes on the env's
  tree in progress. :meth:`file_op` admits one only while no job is outstanding, and a job that
  takes the slot waits for the count to drain before it runs, so the controller's own work on
  the tree (a bring-up's clones, a reset's wipe, a teardown's removal) never overlaps a file op.

The gate is **in-memory and private to** ``EnvironmentService`` (not a DI'd singleton). The
stuck-env pass is handed only the read-only :meth:`in_flight` query, the file surface only
:meth:`file_op`. Entries are created lazily and pruned on a successful teardown (:meth:`discard`).

**Registry-lock scope (implementation pitfall).** ``_registry_lock`` guards only the dict
operations (find-or-create, prune). Each method takes it, looks up (or lazily creates) the
entry into a **local variable**, releases it, then operates on that local entry's ``lock`` /
``slot`` — so one env's in-flight job never serialises another env's gate ops behind the single
registry lock, and the blocking ``slot.acquire()`` in :meth:`job` never holds it. Because each
method holds a **local reference** to the entry, a concurrent :meth:`discard` that removes the
entry from the dict is harmless — the in-flight job keeps operating on (and releasing) the same
entry object it captured.
"""

from __future__ import annotations

import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from enum import StrEnum


class JobKind(StrEnum):
    """The kind of async job holding an env's job slot."""

    bringup = "bringup"
    teardown = "teardown"


class TreeBusy(Exception):
    """A file op refused: a bring-up or a teardown is outstanding for the env — queued or
    running — so the controller is building or removing its tree."""


class SafePoint(StrEnum):
    """The points at which a bring-up re-checks its captured generation (§5.3)."""

    before_apply = "before_apply"  # before the object-apply block (nothing applied on abort)
    awaiting_address = "awaiting_address"  # at every poll for the address (the Service, no more)
    before_pod = "before_pod"  # immediately before create_pod (objects applied, no pod)
    after_pod = "after_pod"  # immediately after create_pod (compensating delete on abort)


@dataclass
class _EnvEntry:
    generation: int = 0
    lock: threading.Lock = field(default_factory=threading.Lock)
    slot: threading.Lock = field(default_factory=threading.Lock)
    in_flight: tuple[JobKind, int] | None = None
    # Jobs submitted to the pool for this env and not yet finished — queued ones included, which
    # is what ``in_flight`` cannot see. Bumped on the API thread by :meth:`submitted`, dropped by
    # :meth:`job`'s exit; the two are one pair, so every submit path runs through the first.
    outstanding: int = 0
    # How many async jobs have STARTED for this env — bumped on every slot acquire (slice 082).
    # ``in_flight`` answers "is one running *right now*", a point-in-time fact and therefore useless
    # to a decision taken across a network call; this answers "did one run since I looked", which is
    # the fact such a decision actually needs. See :meth:`EnvGate.job_epoch`.
    job_epoch: int = 0
    # File ops on the env's tree in progress (:meth:`EnvGate.file_op`), and the condition a job
    # waits on, over ``lock``, for them to drain.
    file_ops: int = 0
    drained: threading.Condition = field(init=False)

    def __post_init__(self) -> None:
        self.drained = threading.Condition(self.lock)


class EnvGate:
    """A per-env-id registry of generation / short lock / single job slot. All methods are fast
    and in-memory except the blocking ``slot`` acquire in :meth:`job`."""

    def __init__(self, on_settled: Callable[[str], None] | None = None) -> None:
        # Fired with NO lock held when an env's last outstanding job finishes — the ① wait's wake
        # (``env_wait.py``, wired to the reconciler). Default None (no-op).
        self._on_settled = on_settled
        self._registry_lock = threading.Lock()
        self._entries: dict[str, _EnvEntry] = {}
        # Seam 1 (design §7): an injectable hook fired at each safe point with NO lock held, so a
        # test can run a competing op there deterministically. Default None (no-op).
        self.on_safe_point: Callable[[SafePoint, str], None] | None = None

    def _entry(self, env_id: str) -> _EnvEntry:
        """Find-or-create the entry under the registry lock; return the local reference. The
        registry lock is released before the caller touches the entry's per-env lock/slot."""
        with self._registry_lock:
            entry = self._entries.get(env_id)
            if entry is None:
                entry = _EnvEntry()
                self._entries[env_id] = entry
            return entry

    def current(self, env_id: str) -> int:
        """The env's current generation (lazily creating the entry). Captured at *submit* time by
        the op scheduling a bring-up (create/start/reset)."""
        entry = self._entry(env_id)
        with entry.lock:
            return entry.generation

    def submitted(self, env_id: str, count: int = 1) -> None:
        """Record ``count`` async jobs handed to the pool for this env (``count=-1`` takes back a
        submit the pool refused). Called on the API thread, so a job that is merely *queued* — the
        window ``in_flight`` reports nothing for — already reads as outstanding."""
        entry = self._entry(env_id)
        with entry.lock:
            entry.outstanding += count

    def quiescent(self, env_id: str) -> bool:
        """Has every job submitted for this env finished? Read-only, and the anchor an ① wait on an
        op route holds out for (``env_wait.py``): only then is the pod any predicate reads the one
        that env's scheduled bring-up created."""
        entry = self._entry(env_id)
        with entry.lock:
            return entry.outstanding == 0

    def supersede(self, env_id: str) -> None:
        """Bump the env's generation (lazily creating the entry) — cancels any in-flight bring-up
        at its next safe point. Called by stop/kill/delete before their pod mutation."""
        entry = self._entry(env_id)
        with entry.lock:
            entry.generation += 1

    def is_current(self, env_id: str, gen: int, safe_point: SafePoint) -> bool:
        """Fire the safe-point hook (NO lock held), then under the short lock report whether
        ``gen`` is still the env's current generation. Called by ``_bring_up`` at its safe
        points; ``False`` means the bring-up was superseded and must abort."""
        hook = self.on_safe_point
        if hook is not None:
            hook(safe_point, env_id)
        entry = self._entry(env_id)
        with entry.lock:
            return gen == entry.generation

    @contextmanager
    def job(self, env_id: str, kind: JobKind) -> Iterator[int]:
        """Hold the env's job slot for the duration of an async job (blocks until any prior job for
        the same env releases it — I2), then until every :meth:`file_op` admitted before the job
        was submitted has finished. Records ``in_flight`` while held; ``yield``s the current
        generation. The entry is captured locally on acquire, so a concurrent :meth:`discard`
        (prune on a successful teardown) is benign."""
        entry = self._entry(env_id)
        entry.slot.acquire()
        try:
            with entry.lock:
                while entry.file_ops:
                    entry.drained.wait()
                entry.in_flight = (kind, entry.generation)
                # The epoch advances on ACQUIRE, so "the epoch is unchanged" means no job has even
                # begun since it was read — which is what an out-of-lock reader needs to know.
                entry.job_epoch += 1
                gen = entry.generation
            yield gen
        finally:
            with entry.lock:
                entry.in_flight = None
                entry.outstanding -= 1
                settled = entry.outstanding == 0
            entry.slot.release()
            if settled and self._on_settled is not None:
                self._on_settled(env_id)

    @contextmanager
    def file_op(self, env_id: str) -> Iterator[None]:
        """Hold the env's tree for one file write or delete. Raises :class:`TreeBusy` on entry when
        a job is outstanding for the env; once admitted, every job submitted meanwhile waits in
        :meth:`job` until this exits. Never touches the slot, so file ops run concurrently with one
        another and with stop/kill."""
        entry = self._entry(env_id)
        with entry.lock:
            if entry.outstanding:
                raise TreeBusy(env_id)
            entry.file_ops += 1
        try:
            yield
        finally:
            with entry.lock:
                entry.file_ops -= 1
                if not entry.file_ops:
                    entry.drained.notify_all()

    def in_flight(self, env_id: str) -> JobKind | None:
        """The kind of the job currently holding the env's slot, or ``None``. Read-only — the
        query the stuck-env pass consults (via ``EnvironmentService.job_in_flight``) to skip an
        env with a live bring-up and to make delete-resume idempotent."""
        entry = self._entry(env_id)
        with entry.lock:
            return entry.in_flight[0] if entry.in_flight is not None else None

    def job_epoch(self, env_id: str) -> int:
        """How many async jobs have **started** for this env (slice 082). Read-only.

        :meth:`in_flight` is a *point-in-time* fact, and a caller that acts on it across slow work
        does a check-then-act: the slot can be taken, the job can mutate the env's pod, and the slot
        can be released again, all inside that caller's window — leaving ``in_flight`` reading
        ``None`` both before and after, as if nothing had happened. That is exactly the window
        ``create_pod``'s ``[delete → recreate]`` of a dead pod lives in, and the departure detector
        (``departure.py``) decides across a 30 s-bounded apiserver read.

        The epoch closes it: capture it alongside the ``in_flight`` check, re-read it before acting,
        and **decline if it moved** — any job that ran under you has invalidated what you learned
        about the env's pod. It only ever increases, so a stale reader can never mistake a new job
        for its own quiet window.

        **Capture the epoch BEFORE asking :meth:`in_flight`** — the order is the mechanism, not a
        detail. The bump happens on the worker thread as the slot is acquired, so a job acquiring
        *between* the two reads lands its bump ahead of a later baseline, folding itself into that
        baseline and going unseen: the reader then compares an epoch that "never moved". Read in the
        right order the two answers are exhaustive and cover disjoint halves of the timeline — a job
        already holding the slot is reported by ``in_flight``; a job that takes it at or after the
        baseline moves the epoch — so a reader that checks **both** cannot be surprised by either.

        (An entry pruned by :meth:`discard` — success-path teardown only — restarts the count at 0.
        A reader that captured a higher epoch therefore sees a *different* value and declines; and
        by then the env's ``metadata.json`` is gone, so every writer is already a no-op.)"""
        entry = self._entry(env_id)
        with entry.lock:
            return entry.job_epoch

    def generation(self, env_id: str) -> int:
        """Introspection (seam 3): peek the generation WITHOUT lazily creating an entry (an
        never-seen env reads 0)."""
        with self._registry_lock:
            entry = self._entries.get(env_id)
        if entry is None:
            return 0
        with entry.lock:
            return entry.generation

    def discard(self, env_id: str) -> None:
        """Prune the entry (on a successful teardown). Env-ids are unique, so this never drops a
        live entry; an in-flight job that captured the entry locally keeps using it."""
        with self._registry_lock:
            self._entries.pop(env_id, None)
