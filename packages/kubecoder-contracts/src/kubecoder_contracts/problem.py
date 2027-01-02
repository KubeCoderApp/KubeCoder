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
    # The env file surface's refusals (slice 245): a file over the size cap, a path that is not
    # under the env's `/work`, and a path naming the wrong kind of entry for the operation.
    file_too_large = "file-too-large"
    path_outside_work = "path-outside-work"
    not_a_file = "not-a-file"
    not_a_directory = "not-a-directory"
    # The editor's gate (worker-api.md, *Capability: editor*): a request without the environment's
    # editor token, and an editor whose socket does not answer.
    editor_token_refused = "editor-token-refused"
    editor_unreachable = "editor-unreachable"
    # The ports the worker ends the HTTPS of (worker-api.md, *Capability: https*): a worker that
    # holds no certificate, and a port that no program answers on.
    certificate_missing = "certificate-missing"
    program_unreachable = "program-unreachable"
    internal = "internal"


class Problem(BaseModel):
    """An RFC 9457 problem document. Extension members are allowed."""

    model_config = ConfigDict(extra="allow", populate_by_name=True)

    type: str
    title: str
    status: int
    detail: str | None = None
