"""The repo-owned manifest: `.kubecoder/config.yaml` (D038).

This is the source of truth for an environment's *shape*. The controller reads it
from the on-disk checkout on every (re)constitution (it clones the repos itself and
reconciles services + the pod from this file). Authoring keys are plain/lowercase, so
this model uses field names directly; only multi-word keys are aliased (`codeTunnel`,
`autoStart`, `workingDir`).
"""

from __future__ import annotations

import re
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, model_validator

from .environment import GithubLevel, PortType

# RFC 1123 DNS label: lowercase alphanumeric + `-`, start/end alphanumeric, <=63 chars.
# A tool `name` is both the cexec selector and the pod container name (D078), so it must
# be a valid Kubernetes container name.
_DNS_LABEL = re.compile(r"^[a-z0-9]([-a-z0-9]*[a-z0-9])?$")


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
    # Tri-state per-cluster write opt-ins (D085): None = absent = inherit the controller
    # global default; explicit True/False forces the grant. ManifestBase has no alias
    # generator, so the camelCase authoring keys are set explicitly.
    kube_dev_write: bool | None = Field(default=None, alias="kubeDevWrite")
    kube_prd_write: bool | None = Field(default=None, alias="kubePrdWrite")


class ManifestCodeTunnel(ManifestBase):
    auto_start: bool = Field(default=True, alias="autoStart")  # always-on by default (D057)


class ManifestPort(ManifestBase):
    name: str
    port: int
    type: PortType = PortType.http


class Preamble(ManifestBase):
    facts: list[str] = Field(default_factory=list)


class ManifestToolEnv(ManifestBase):
    """A plain name/value env var on a tool sidecar (D078).

    `name`/`value` only — both required. Because `ManifestBase` is `extra="forbid"`, a
    `valueFrom` (or any other) key is rejected as an unknown key, so a tool sidecar gets no
    projected catalog secrets (no secret refs).
    """

    name: str
    value: str


class ManifestTool(ManifestBase):
    """An inline tool-sidecar declaration, modeled on the Jenkins `containerTemplate` (D078).

    Each tool becomes a native sidecar (controller-composed) sharing /work + the home with the
    dev container and idling exec-ready for `cexec`. The keep-alive defaults (`command=["cat"]`,
    `tty=True`) live in this model. `resources` is an opaque k8s mapping the controller consumes
    raw — only the required `limits.memory` presence is enforced here.
    """

    name: str  # the cexec selector + pod container name; RFC 1123 DNS label
    image: str
    command: list[str] = Field(default_factory=lambda: ["cat"])  # keep-alive default
    args: list[str] = Field(default_factory=list)
    tty: bool = True  # keep-alive default; single word -> no alias
    working_dir: str | None = Field(default=None, alias="workingDir")
    env: list[ManifestToolEnv] = Field(default_factory=list)
    resources: dict[str, Any]  # raw k8s resources block; required to carry limits.memory

    @model_validator(mode="after")
    def _validate_tool(self) -> ManifestTool:
        if not _DNS_LABEL.fullmatch(self.name) or len(self.name) > 63:
            raise ValueError(
                f"tool name {self.name!r} is not a valid RFC 1123 DNS label "
                "(lowercase alphanumeric and '-', must start/end alphanumeric, <=63 chars)"
            )
        limits = self.resources.get("limits")
        memory = limits.get("memory") if isinstance(limits, dict) else None
        if not memory or (isinstance(memory, str) and not memory.strip()):
            raise ValueError(
                f"tool {self.name!r} must declare resources.limits.memory "
                "(author-supplied images run on the shared tainted node — D044/D078)"
            )
        return self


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
    tools: list[ManifestTool] = Field(default_factory=list)  # inline tool sidecars (D078)
    secrets: dict[str, str] = Field(default_factory=dict)  # ENV_VAR_NAME -> catalog name
    packages: list[str] = Field(default_factory=list)  # apt packages installed before `setup`
    setup: list[str] = Field(default_factory=list)  # hooks run after clone, in cwd
    code_tunnel: ManifestCodeTunnel | None = Field(default=None, alias="codeTunnel")
    preamble: Preamble = Field(default_factory=Preamble)
    ports: list[ManifestPort] = Field(default_factory=list)

    @model_validator(mode="after")
    def _validate_tool_names(self) -> Manifest:
        # Both tools and services become container names in the same pod (D078), so tool names
        # must be unique among tools AND must not collide with any declared service name.
        seen: set[str] = set()
        for tool in self.tools:
            if tool.name in seen:
                raise ValueError(f"duplicate tool name {tool.name!r}")
            seen.add(tool.name)
        service_names = {
            service.use if isinstance(service, ServiceSelector) else service
            for service in self.services
        }
        for tool in self.tools:
            if tool.name in service_names:
                raise ValueError(
                    f"tool name {tool.name!r} collides with a declared service name"
                )
        return self
