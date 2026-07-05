"""RepoCleanupService — the operator-driven dead-weight cleanup action (EP-01, slice 058, D122).

``POST /environments/{envId}/repos/cleanup`` deletes exactly ONE reported dead-weight repo copy
(a shadowed per-env checkout or an orphaned shared clone) and nothing else. It is the ONLY path
that removes such a copy — no lifecycle op auto-deletes one (CT-13).

Safety is enforced by construction: the service re-detects the env's current dead-weight copies
(with the same M1 fail-safe project shared-union the store uses) and refuses (``409``) any
``(kind, location)`` that is not a currently-reported copy — so a still-shared clone, a live work
tree, an incomplete-union project's would-be-orphaned clone, or a stale report is never deleted
(CT-12 / Q2). The storage delete additionally ``resolve()`` + ``is_relative_to`` guards the target
within ``work/`` (shadowed) / ``repos/`` (orphaned) against a symlink escape (m4).

Takes no ``EnvGate`` lock: it is operator-driven, rare, deletes exactly one bounded subtree with an
``ignore_errors`` rmtree, and the M1 fail-safe closes the one dangerous overlap with a concurrent
shared ``clone_if_absent`` (plan §8). Runs off the event loop via ``anyio.to_thread`` at the route.
"""

from __future__ import annotations

import logging
from pathlib import PurePosixPath

from kubecoder_contracts import (
    DeadWeightKind,
    Environment,
    ProblemType,
    RepoCleanupRequest,
)

from . import naming
from .dead_weight import DeadWeightDetector
from .errors import ProblemException
from .manifest_reader import load_manifest_or_none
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
    ) -> None:
        self._meta = metadata_store
        self._store = store
        self._storage = storage
        self._detector = detector

    def cleanup(self, env_id: str, request: RepoCleanupRequest) -> Environment:
        meta = self._meta.read(env_id)
        if meta is None:
            raise ProblemException(
                404, ProblemType.not_found, f"environment {env_id!r} not found"
            )
        self._reject_bad_location(request.location)

        # Re-detect current copies with the M1 fail-safe project shared-union (an incomplete-union
        # project reports no orphaned copy, so an orphaned delete during an incomplete window falls
        # through to the 409 below — the still-shared clone is never deleted).
        manifest = load_manifest_or_none(self._storage.work_dir(env_id), meta.repo)
        index = self._detector.build_index(self._project_env_ids(env_id))
        copies = self._detector.detect(env_id, meta, manifest, index)

        match = next(
            (
                c
                for c in copies
                if c.kind == request.kind and c.location == request.location
            ),
            None,
        )
        if match is None:
            # Not a currently-reported dead-weight copy: a still-shared clone / a live work tree /
            # an incomplete-union project's clone / a stale report — refuse, delete nothing (Q4).
            raise ProblemException(
                409,
                ProblemType.conflict,
                "target is not a currently-reported dead-weight copy",
            )

        try:
            if match.kind == DeadWeightKind.shadowed:
                self._storage.remove_shadowed_copy(env_id, match.location)
            else:
                self._storage.remove_orphaned_shared_repo(env_id, match.location)
        except RepoPathEscape as exc:
            # The reported copy is a symlink whose target resolves OUTSIDE the env's work/ (or the
            # project's repos/): the storage guard refused the delete (no data loss), but that is an
            # on-disk state conflict, not a malformed request — surface it as a 409 (the same
            # refusal family as an unreported target above), never a 500.
            raise ProblemException(
                409,
                ProblemType.conflict,
                "target is not a genuine in-tree dead-weight copy",
            ) from exc
        logger.info(
            "env %s repo cleanup: deleted %s copy at %s",
            env_id,
            match.kind.value,
            match.location,
        )

        env = self._store.get(env_id)
        if env is None:  # the env raced away between the read above and here
            raise ProblemException(
                404, ProblemType.not_found, f"environment {env_id!r} not found"
            )
        return env

    def _project_env_ids(self, env_id: str) -> list[str]:
        slug, _hash = naming.split_env_id(env_id)
        return [
            eid for eid in self._meta.list_env_ids() if naming.split_env_id(eid)[0] == slug
        ]

    @staticmethod
    def _reject_bad_location(location: str) -> None:
        """Structurally validate a cleanup ``location`` → ``422`` on a malformed one. Reject an
        empty, absolute, or ``..``-traversing value; ALLOW an interior ``/`` (a shadowed location
        may legitimately be ``a/b`` — ``ExtraRepo.path`` may carry segments). This is the
        first-line guard; the storage delete adds a resolve()+is_relative_to escape guard (m4)."""
        if not location or location.startswith("/"):
            raise ProblemException(
                422, ProblemType.validation_error, "location must be a relative path"
            )
        if ".." in PurePosixPath(location).parts:
            raise ProblemException(
                422,
                ProblemType.validation_error,
                "location must not contain a '..' segment",
            )
