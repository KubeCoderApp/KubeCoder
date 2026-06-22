"""Sync shapes — the per-env ``POST /environments/{envId}/sync`` request/response on
surface ① (controller). See KubeCoderSpecs/api/controller-api.md.

Sync is a **light touch** (D045/D090): it reconciles the env to its on-disk manifest —
the composition reconcile + restart-on-fingerprint, gated on the request ``mode`` as before —
**clones a newly-declared (missing) extra** repo, and **never pulls or deletes** an
already-present checkout (a present repo, clean or with in-flight work, is left exactly as it
was; a checkout dropped from the manifest stays on disk). It detects which manifest edits need
a pod restart by comparing the freshly-composed candidate against the running pod+Service, and
gates the outcome on a request ``mode``:

- ``safe-sync`` (default) — no restart-needed delta → reconcile the repos; a restart-needed
  delta → ``409 restart-required`` (the deltas ride the problem body), no restart.
- ``partial-sync`` — reconcile the repos; never restart; return the deltas
  detected-but-unapplied.
- ``full-sync`` — reconcile the repos, then trigger the existing stop→start restart; return
  ``restartPerformed = true`` (the restart was *initiated*, not awaited-to-Ready).

The restart-needed deltas are a plain list of field-class labels (D4): no old→new value
detail. Each repo result is keyed by its checkout path under ``/work`` (D7).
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


class RestartDeltaField(StrEnum):
    """A restart-needed field class — the level the controller reports at (D4)."""

    profile = "profile"
    services = "services"
    ports = "ports"
    secrets = "secrets"
    github = "github"
    memory = "memory"
    tools = "tools"  # a manifest tool-sidecar content edit / add / remove (slice 023, D5)


class RepoSyncOutcome(StrEnum):
    """What sync did to one repo checkout.

    The light-touch controller (D045/D090) only ever emits ``cloned`` — a present checkout is
    omitted from the result, not reported as ``pulled`` / ``up-to-date`` / ``skipped``. The
    other values are retained as wire-shape surface, not narrowed away."""

    pulled = "pulled"
    cloned = "cloned"
    up_to_date = "up-to-date"
    skipped = "skipped"


class RepoSyncResult(CamelModel):
    """One repo's sync outcome, keyed by its checkout path under ``/work`` (D7)."""

    path: str  # primary = the repo's own dir name; extra = its manifest path
    outcome: RepoSyncOutcome
    # `reason` carries the `skipped` explanation; the light-touch controller (D045/D090) never
    # emits `skipped`, so it leaves `reason` null in practice.
    reason: str | None = None


class SyncRequest(CamelModel):
    """The sync request body. ``mode`` defaults to ``safe-sync`` so a body-less POST is a
    safe-sync (the route param also carries a default value so an absent body is accepted)."""

    mode: SyncMode = SyncMode.safe_sync


class SyncResult(CamelModel):
    """The ``200`` sync response."""

    mode: SyncMode
    repos: list[RepoSyncResult] = Field(default_factory=list)
    restart_needed: list[RestartDeltaField] = Field(default_factory=list)
    restart_performed: bool = False  # true only when a full-sync initiated stop→start
