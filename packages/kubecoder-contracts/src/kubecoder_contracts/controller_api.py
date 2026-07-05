"""Surface ① request/response models that are not the `Environment` itself:
create request, repo discovery, profiles, capacity, and the generic list envelope.
See KubeCoderSpecs/api/controller-api.md.
"""

from __future__ import annotations

from datetime import datetime
from enum import StrEnum

from pydantic import Field

from ._base import CamelModel
from .environment import DeadWeightKind, EnvStatus


class ListResponse[T](CamelModel):
    items: list[T] = Field(default_factory=list)


class CreateEnvironmentRequest(CamelModel):
    repo: str  # "owner/Name" — the ONLY field (D027)


class RenameEnvironmentRequest(CamelModel):
    name: str  # the new display name; empty string is a valid clear (controller trims/validates)


class RepoCleanupRequest(CamelModel):
    """Selects which reported dead-weight repo copy to delete (EP-01)."""

    kind: DeadWeightKind
    location: str  # the on-disk locator from the reported DeadWeightCopy, round-tripped verbatim


class RepoSort(StrEnum):
    name = "name"
    last_activity = "last-activity"


class RepoItem(CamelModel):
    repo: str  # owner/Name
    namespace: str
    name: str
    description: str | None = None
    last_activity_at: datetime | None = None  # repo pushed_at; for sort=last-activity


class ScoredRepoItem(RepoItem):
    # Sum of the per-query-token minimum prefix-anchored Damerau-Levenshtein distances
    # over the repo namespace + name (slice 010 / D076); lower is a closer fuzzy match.
    distance: int


class CodeTunnelProfile(CamelModel):
    auto_start: bool = False


class ProfileItem(CamelModel):
    name: str
    capabilities: list[str] = Field(default_factory=list)
    default_memory_limit: str  # from the profile's main-container YAML (D030)
    code_tunnel: CodeTunnelProfile = Field(default_factory=CodeTunnelProfile)


class CapacityEnvironment(CamelModel):
    env_id: str
    status: EnvStatus
    memory_limit: str


class CapacityView(CamelModel):
    node: str
    allocatable_memory: str
    running_total_memory: str
    available_memory: str
    environments: list[CapacityEnvironment] = Field(default_factory=list)
