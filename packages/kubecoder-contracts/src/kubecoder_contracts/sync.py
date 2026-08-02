"""Sync shapes — the per-env ``POST /environments/{envId}/sync`` request/response on
surface ① (controller). See KubeCoderSpecs/api/controller-api.md.

Sync is a **light touch** (D045/D090): it reconciles the env to its on-disk manifest —
the composition reconcile + restart-on-fingerprint, gated on the request ``mode`` as before —
**clones a newly-declared (missing) extra** repo, and **never pulls or deletes** an
already-present checkout (a present repo, clean or with in-flight work, is left exactly as it
was; a checkout dropped from the manifest stays on disk). It detects which manifest edits need
a pod restart by comparing the freshly-composed candidate against the running pod+Service, and
gates the outcome on a request ``mode``:

- ``safe-sync`` (default) — nothing detected → reconcile the repos; a restart-needed change →
  ``409 restart-required`` (the reason rides the problem body's ``restartReason`` extension),
  no restart.
- ``partial-sync`` — reconcile the repos; never restart; return the reason detected-but-unapplied.
- ``full-sync`` — reconcile the repos, then trigger the existing stop→start restart; return
  ``restartPerformed = true`` (the restart was *initiated*, not awaited-to-Ready).

What crosses the wire is **one human-readable reason**, not a machine-readable field list: the
restart-fingerprint members stay controller-internal, and the reason is class-level prose naming
which *classes* of thing changed (``"the exposed ports and the secret mappings changed"``). It
never interpolates a manifest value — no port number, no secret or service name — so a consumer
rendering it into a size-bounded surface has a bounded line. Each repo result is keyed by its
checkout path under ``/work`` (D7).
"""

from __future__ import annotations

from enum import StrEnum

from pydantic import Field

from ._base import CamelModel


class SyncMode(StrEnum):
    """The request mode (default ``safe-sync``)."""

    safe_sync = "safe-sync"
    partial_sync = "partial-sync"
    full_sync = "full-sync"


class RepoSyncOutcome(StrEnum):
    """What sync did to one repo checkout.

    The light-touch controller (D045/D090) emits ``cloned`` for a newly-cloned missing extra; a
    present checkout is omitted from the result rather than reported."""

    cloned = "cloned"


class RepoSyncResult(CamelModel):
    """One repo's sync outcome, keyed by its checkout path under ``/work`` (D7)."""

    path: str  # primary = the repo's own dir name; extra = its manifest path
    outcome: RepoSyncOutcome


class SyncRequest(CamelModel):
    """The sync request body. ``mode`` defaults to ``safe-sync`` so a body-less POST is a
    safe-sync (the route param also carries a default value so an absent body is accepted)."""

    mode: SyncMode = SyncMode.safe_sync


class SyncResult(CamelModel):
    """The ``200`` sync response."""

    mode: SyncMode
    repos: list[RepoSyncResult] = Field(default_factory=list)
    # Why a restart is needed, as prose; ``None`` = nothing was detected. It means DETECTED, not
    # left-unapplied: a full-sync returns the same reason alongside ``restart_performed`` — whether
    # this sync applied it is the caller's routing, not this field's meaning.
    restart_reason: str | None = None
    restart_performed: bool = False  # true only when a full-sync initiated stop→start
