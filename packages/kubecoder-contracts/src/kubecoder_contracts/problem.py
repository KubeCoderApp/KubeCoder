"""RFC 9457 problem+json — the error body for every non-2xx on every REST surface.

`type` is a stable slug. Extension members (e.g. the admission gate's three memory
quantities) are carried via `extra="allow"`. See KubeCoderSpecs/api/README.md.
"""

from __future__ import annotations

from enum import StrEnum

from pydantic import BaseModel, ConfigDict


class ProblemType(StrEnum):
    """Canonical, stable `type` slugs."""

    unauthenticated = "unauthenticated"
    forbidden = "forbidden"
    not_found = "not-found"
    validation_error = "validation-error"
    namespace_not_whitelisted = "namespace-not-whitelisted"
    admission_blocked = "admission-blocked"
    conflict = "conflict"
    name_conflict = "name-conflict"
    restart_required = "restart-required"
    worker_unreachable = "worker-unreachable"
    github_unreachable = "github-unreachable"
    secret_catalog_unavailable = "secret-catalog-unavailable"
    capability_unavailable = "capability-unavailable"
    session_busy = "session-busy"
    internal = "internal"


class Problem(BaseModel):
    """An RFC 9457 problem document. Extension members are allowed."""

    model_config = ConfigDict(extra="allow", populate_by_name=True)

    type: str
    title: str
    status: int
    detail: str | None = None
