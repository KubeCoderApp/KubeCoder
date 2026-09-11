"""RepoCleanupService — the operator-driven dead-weight cleanup action (EP-01, slice 058, D122).

``POST /environments/{envId}/repos/cleanup`` removes **all** of the env's currently-reported
dead-weight repo copies (shadowed per-env checkouts and orphaned shared clones) and nothing else.
It is the ONLY path that removes such a copy — no lifecycle op auto-deletes one (CT-13).

The action takes no request body (slice 103): it re-detects the env's dead weight (with the same M1
fail-safe project shared-union the store uses) and removes exactly what it detected. Safety is
therefore enforced by construction rather than by vetting a caller-supplied target — a still-shared
clone, a live work tree and an incomplete-union project's would-be-orphaned clone are never detected
and so never deleted (CT-12 / Q2). Detecting nothing is a SUCCESS with an unchanged env, not a
refusal: the action means "make it so", and running it twice is the same as running it once.

The storage delete additionally ``resolve()`` + ``is_relative_to`` guards each target within
``work/`` (shadowed) / ``repos/`` (orphaned) against a symlink escape (m4). That guard is per copy
and the removals are not transactional, so a refused copy does not stop or undo the others.

Takes no ``EnvGate`` lock: it is operator-driven, rare, deletes bounded subtrees with an
``ignore_errors`` rmtree, and the M1 fail-safe closes the one dangerous overlap with a concurrent
shared ``clone_if_absent`` (plan §8) — and holding no metadata env lock is also what lets it
reconcile inline (the lock-ordering invariant in ``change_reconciler.py``). It drives that reconcile
itself so the removal reaches the pushed env state as it lands: ``issues`` and ``cleanup_pending``
both move here, and a VS Code window renders its dead-weight warning off that record (slice 173).
Runs off the event loop via ``anyio.to_thread`` at the route.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from pathlib import PurePosixPath

from kubecoder_contracts import (
    DeadWeightCopy,
    DeadWeightKind,
    ProblemType,
    RepoCleanupResult,
)

from . import naming
from .dead_weight import DeadWeightDetector
from .errors import ProblemException
from .metadata import MetadataStore
from .storage import RepoPathEscape, StorageManager
from .store import EnvironmentStore

logger = logging.getLogger(__name__)


class RepoCleanupService:
    def __init__(
        self,
        *,
        metadata_store: MetadataStore,
        store: EnvironmentStore,
        storage: StorageManager,
        detector: DeadWeightDetector,
        reconcile: Callable[[str], None],
    ) -> None:
        self._meta = metadata_store
        self._store = store
        self._storage = storage
        self._detector = detector
        self._reconcile = reconcile

    def cleanup(self, env_id: str) -> RepoCleanupResult:
        meta = self._meta.read(env_id)
        if meta is None:
            raise ProblemException(404, ProblemType.not_found, f"environment {env_id!r} not found")

        # Re-detect current copies with the M1 fail-safe project shared-union: the removal set is
        # whatever the detector reports NOW. An incomplete-union project reports no orphaned copy,
        # so a bulk cleanup during an incomplete window deletes none — the still-shared clone is
        # never deleted.
        index = self._detector.build_index(self._project_env_ids(env_id))
        copies = self._detector.detect(env_id, meta, index)

        removed: list[DeadWeightCopy] = []
        left_in_place: list[DeadWeightCopy] = []
        for copy in copies:
            if not self._is_addressable(copy.location):
                logger.warning(
                    "env %s repo cleanup: %s copy at %s is not a location we will delete; "
                    "left in place",
                    env_id,
                    copy.kind.value,
                    copy.location,
                )
                left_in_place.append(copy)
                continue
            try:
                if copy.kind == DeadWeightKind.shadowed:
                    self._storage.remove_shadowed_copy(env_id, copy.location)
                else:
                    self._storage.remove_orphaned_shared_repo(env_id, copy.location)
            except RepoPathEscape:
                # The reported copy is a symlink whose target resolves OUTSIDE the env's work/ (or
                # the project's repos/): the storage guard refused the delete (no data loss). That
                # is an on-disk state conflict, not a malformed request — it becomes the 409 below,
                # never a 500.
                logger.warning(
                    "env %s repo cleanup: %s copy at %s escapes the env tree; left in place",
                    env_id,
                    copy.kind.value,
                    copy.location,
                )
                left_in_place.append(copy)
                continue
            removed.append(copy)
            logger.info(
                "env %s repo cleanup: deleted %s copy at %s",
                env_id,
                copy.kind.value,
                copy.location,
            )

        # Reconciled on BOTH exits below, and unconditionally: the removals are not transactional
        # and the 409 arm does not roll back, so a refusal still leaves copies deleted. A pass that
        # detected nothing changes nothing, and both gates behind this (the hub's whole-Environment
        # compare and the D166 detail compare) stay quiet on an unchanged projection.
        self._reconcile(env_id)

        if left_in_place:
            # Per copy, NOT a rollback: the removals are not transactional, so every copy that was
            # not refused is already gone. The detail states BOTH counts rather than asserting
            # either direction — "the others were removed" is false when every reported copy was
            # refused (that is reachable), and "nothing happened" is false in the mixed case. It
            # states no cause either: the two refusal arms differ (a location we will not address
            # at all vs. one that escapes the tree) and only the second is an escape, so a single
            # named cause would be false for one of them. The extensions name each copy per side.
            raise ProblemException(
                409,
                ProblemType.conflict,
                "some leftover repository copies could not be removed",
                detail=(
                    f"{len(removed)} of {len(copies)} leftover repository copies removed; "
                    f"{len(left_in_place)} left in place because the location reported for them "
                    "is not one the controller will delete."
                ),
                extensions={
                    "removedCopies": [c.model_dump(mode="json", by_alias=True) for c in removed],
                    "leftInPlaceCopies": [
                        c.model_dump(mode="json", by_alias=True) for c in left_in_place
                    ],
                },
            )

        env = self._store.get(env_id)
        if env is None:  # the env raced away between the read above and here
            raise ProblemException(404, ProblemType.not_found, f"environment {env_id!r} not found")
        return RepoCleanupResult(**dict(env), removed_copies=removed)

    def _project_env_ids(self, env_id: str) -> list[str]:
        slug, _hash = naming.split_env_id(env_id)
        return [eid for eid in self._meta.list_env_ids() if naming.split_env_id(eid)[0] == slug]

    @staticmethod
    def _is_addressable(location: str) -> bool:
        """Whether a DETECTED location may be pointed at the removal primitives at all. A shadowed
        copy's location is an ``ExtraRepo.path`` and an orphaned copy's is a clone directory name;
        the contract validates ``repos[].path`` at parse, so neither is empty, absolute or
        ``..``-traversing. An interior ``/`` is ALLOWED (``a/b`` is legitimate). Kept as defence in
        depth over the delete primitive, ahead of the storage resolve()+is_relative_to escape
        guard (m4)."""
        if not location or location.startswith("/"):
            return False
        return ".." not in PurePosixPath(location).parts
