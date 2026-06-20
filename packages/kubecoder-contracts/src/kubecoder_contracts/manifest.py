"""The repo-owned manifest: `.kubecoder/config.yaml` (D038).

This is the source of truth for an environment's *shape*. The controller reads it
from the on-disk checkout on every (re)constitution (it clones the repos itself and
reconciles services + the pod from this file). Authoring keys are plain/lowercase, so
this model uses field names directly (only `codeTunnel` is aliased).
"""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict, Field

from .environment import GithubLevel, PortType


class ManifestBase(BaseModel):
    model_config = ConfigDict(extra="forbid", populate_by_name=True)


class ExtraRepo(ManifestBase):
    url: str
    path: str  # cloned into /work/<path>
    ref: str | None = None


class ServiceSelector(ManifestBase):
    use: str  # catalog service name
    expose: list[int] = Field(default_factory=list)  # ports opted into the LB Service


class ManifestCapabilities(ManifestBase):
    github: GithubLevel = GithubLevel.none


class ManifestCodeTunnel(ManifestBase):
    auto_start: bool = Field(default=True, alias="autoStart")  # always-on by default (D057)


class ManifestPort(ManifestBase):
    name: str
    port: int
    type: PortType = PortType.http


class Preamble(ManifestBase):
    facts: list[str] = Field(default_factory=list)


class Manifest(ManifestBase):
    """Parsed `.kubecoder/config.yaml`."""

    profile: str | None = None  # else the controller's default profile
    ref: str | None = None  # branch to check out (the repo declares it — D027)
    repos: list[ExtraRepo] = Field(default_factory=list)  # extra repos besides this one
    # Relative to /work; where Claude launches & picks up its CLAUDE.md (D041). Optional so a
    # default-branch *redirection* manifest can be just `ref: <branch>`; the controller defaults
    # it to the repo's own directory name when absent.
    cwd: str | None = None
    capabilities: ManifestCapabilities = Field(default_factory=ManifestCapabilities)
    services: list[str | ServiceSelector] = Field(default_factory=list)
    secrets: dict[str, str] = Field(default_factory=dict)  # ENV_VAR_NAME -> catalog name
    packages: list[str] = Field(default_factory=list)  # apt packages installed before `setup`
    setup: list[str] = Field(default_factory=list)  # hooks run after clone, in cwd
    code_tunnel: ManifestCodeTunnel | None = Field(default=None, alias="codeTunnel")
    preamble: Preamble = Field(default_factory=Preamble)
    ports: list[ManifestPort] = Field(default_factory=list)
