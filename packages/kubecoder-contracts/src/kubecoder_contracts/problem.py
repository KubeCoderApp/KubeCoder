"""RFC 9457 problem+json — the error body for every non-2xx on every REST surface.

`type` is a stable slug. Extension members (e.g. the admission gate's three memory
quantities) are carried via `extra="allow"`. See docs/api/README.md.
"""

from __future__ import annotations

from enum import StrEnum

from pydantic import BaseModel, ConfigDict


class ProblemType(StrEnum):
    """Canonical, stable `type` slugs."""

    unauthenticated = "unauthenticated"
    forbidden = "forbidden"
    not_found = "not-found"
    # `not-found` is an env with no record; this is a record still on the share that the
    # controller could not read. Retryable, and never a departure.
    environment_unreadable = "environment-unreadable"
    validation_error = "validation-error"
    namespace_not_whitelisted = "namespace-not-whitelisted"
    admission_blocked = "admission-blocked"
    conflict = "conflict"
    name_conflict = "name-conflict"
    worker_unreachable = "worker-unreachable"
    github_unreachable = "github-unreachable"
    secret_catalog_unavailable = "secret-catalog-unavailable"
    capability_unavailable = "capability-unavailable"
    session_busy = "session-busy"
    # A session that exists but cannot take the request now. Retryable, unlike `not-found`.
    session_unavailable = "session-unavailable"
    internal = "internal"


class Problem(BaseModel):
    """An RFC 9457 problem document. Extension members are allowed."""

    model_config = ConfigDict(extra="allow", populate_by_name=True)

    type: str
    title: str
    status: int
    detail: str | None = None
