"""The `Environment` resource — the central object of surface ① (controller REST API)
and the `data` payload of surface ② (events). One schema for reads *and* events.

Because one schema serves both surfaces, it mirrors **two** markdown contracts and a field
change moves both in lockstep: KubeCoderSpecs/api/controller-api.md (the `Environment`
resource block) and KubeCoderSpecs/api/controller-events.md (the `environment.ready`
example, whose `data` is a full snapshot).
"""

from __future__ import annotations

from datetime import datetime
from enum import StrEnum

from pydantic import Field

from ._base import CamelModel
from .session import SessionState
from .setup_status import SetupStatus
from .worker_api import TunnelState


class EnvStatus(StrEnum):
    """Environment lifecycle state machine (D012)."""

    provisioning = "provisioning"
    running = "running"
    stopping = "stopping"
    stopped = "stopped"
    starting = "starting"
    deleting = "deleting"
    error = "error"

    @property
    def counts_against_admission(self) -> bool:
        """Running set for the admission gate (D013): provisioning|starting|running."""
        return self in {EnvStatus.provisioning, EnvStatus.starting, EnvStatus.running}


class PortType(StrEnum):
    http = "http"
    https = "https"
    tcp = "tcp"
    udp = "udp"
    tcp_udp = "tcp/udp"


class GithubLevel(StrEnum):
    none = "none"
    rw = "rw"


class DeadWeightKind(StrEnum):
    """What kind of dead-weight repo copy the controller detected."""

    shadowed = "shadowed"  # a per-env checkout left behind after the repo became shared
    orphaned = "orphaned"  # a shared clone left behind after the repo became non-shared


class DeadWeightCopy(CamelModel):
    """One dead-weight repo copy reported on the env status snapshot (operator-cleanable)."""

    kind: DeadWeightKind
    repo: str  # free-form controller-authored display identity for the copy
    location: str  # controller-authored on-disk locator the cleanup action consumes


class PodRestart(CamelModel):
    """Why a running pod involuntarily restarted (slice 007, #14).

    Set on `PodInfo.restart` only when the controller detects an involuntary restart
    (eviction, OOMKilled, node drain, container `Error`/crash) from the pod's container
    statuses; absent on a clean pod. The `reason` is the raw k8s reason string (e.g.
    `OOMKilled`, `Error`, `CrashLoopBackOff`, `Evicted`) — a free string, not a closed
    enum, since the kubelet/runtime set it from an open set. `exit_code` is the
    last-terminated container `exitCode` where one applies (e.g. 137 for `OOMKilled`).
    """

    reason: str
    exit_code: int | None = None


class PodInfo(CamelModel):
    phase: str  # mirrors k8s pod phase
    ready: bool  # k8s pod Ready = AND of all containers
    node_name: str | None = None
    started_at: datetime | None = None
    restart_count: int = 0
    restart: PodRestart | None = None  # set on an involuntary restart (D046 additive surfacing)


class ClaudeCodeCapability(CamelModel):
    enabled: bool
    session_state: SessionState | None = None  # running | stopped | None


class CodeTunnelCapability(CamelModel):
    enabled: bool
    auto_start: bool = False
    state: TunnelState = TunnelState.inactive  # inactive | starting | login_required | active
    # an https link that 307-redirects (through the controller) to the vscode://
    # deep link, so it is tappable in clients like Telegram (D089)
    url: str | None = None


class GithubCapability(CamelModel):
    level: GithubLevel


class SambaCapability(CamelModel):
    """Whether env pods carry the Samba `/work` sidecar (D170; the switch itself is D139).

    **Deployment-wide, not per-env**: the controller composes the sidecar into *every* env pod
    when the `controllerConfig.samba` block is present and into none when it is absent, so this
    flag is identical on every environment in a snapshot. It is not a per-env toggle, and no
    manifest can opt an env in or out. Consumers that render the SMB share (host from
    `Endpoints.dns_name`, share fixed at `work`) gate on it so a samba-less deployment shows no
    share; they apply their own status/reachability gates on top — `enabled` says the sidecar is
    composed, not that it is up.
    """

    enabled: bool


class Capabilities(CamelModel):
    claude_code: ClaudeCodeCapability
    code_tunnel: CodeTunnelCapability
    github: GithubCapability
    samba: SambaCapability


class ExposedPort(CamelModel):
    port: int
    type: PortType
    url: str | None = None


class ServiceStatus(CamelModel):
    name: str
    state: str  # ready | ... (derived from the native sidecar)
    exposed_ports: list[ExposedPort] = Field(default_factory=list)


class Port(CamelModel):
    name: str
    port: int
    type: PortType
    url: str | None = None


class Endpoints(CamelModel):
    dns_name: str
    # explicit alias: to_camel would yield "loadBalancerIp", but the wire key is
    # "loadBalancerIP" (controller-api.md). Held for the env's lifetime, even stopped.
    load_balancer_ip: str | None = Field(default=None, alias="loadBalancerIP")


class Storage(CamelModel):
    env_folder: str


class ErrorInfo(CamelModel):
    type: str
    title: str
    detail: str | None = None
    time: datetime


class IssueSeverity(StrEnum):
    """How bad an `EnvIssue` is (D165). The demarcation IS the enum, not slice trivia.

    Exactly two levels, and deliberately **no `info`**: a level nobody acts on gets
    ignored, and an ignored level is worse than an absent one. Adding a third is a new
    decision, not an omission for an implementer to correct.
    """

    error = "error"  # the environment can't start
    warning = "warning"  # everything else


class EnvIssue(CamelModel):
    """One entry in the environment's single error/warning channel (D165).

    An entry is **pure prose** — a severity, a title, an optional detail and an optional
    time. There is no `kind`, no id and no machine-readable discriminator, so a consumer
    renders entries generically and never branches on issue identity. An entry also
    carries no action and no action payload: where an operator action exists, a separate
    flag carries it (`Environment.cleanup_pending`), and the entry's prose is what points
    the operator at the function.

    `time` is optional by design: it is set for an issue recorded when it happened, and
    null for one re-derived on every read, where a detection timestamp of "now" would be
    noise. `detail` omitted is equally normal — a title-only entry is valid.

    This model is deliberately **not wire-only**. It is designed for two homes — the wire
    shape of `Environment.issues`, and the shape the controller persists as an env's
    stored issue list — so it must round-trip through plain JSON persistence as
    faithfully as through the API.
    """

    severity: IssueSeverity
    title: str
    detail: str | None = None
    time: datetime | None = None


class Environment(CamelModel):
    """The full environment snapshot returned by reads and embedded in events."""

    env_id: str  # <slug>-<6 hex>; slug = lower(namespace-project) (D027)
    name: str | None = None  # optional display name; null when unset (falls back to env_id)
    repo: str  # owner/Name — the create reference
    ref: str | None = None  # branch from the manifest (D027), not a create input
    profile: str
    status: EnvStatus
    status_reason: str | None = None

    pod: PodInfo | None = None  # null while stopped/deleting
    # advisory setup status, the SAME SetupStatus shape as WorkerStatus.setup (D-1); absent
    # when there is no setup status (a stopped env / before the worker has written it)
    setup: SetupStatus | None = None

    # the one error/warning channel (D165) — ALWAYS PRESENT, `[]` when the env has none;
    # never null, never absent
    issues: list[EnvIssue] = Field(default_factory=list)
    # the actionability an issue entry deliberately does not carry: true when the env has
    # dead weight the bulk repo cleanup would remove
    cleanup_pending: bool = False

    capabilities: Capabilities
    services: list[ServiceStatus] = Field(default_factory=list)
    ports: list[Port] = Field(default_factory=list)
    endpoints: Endpoints
    # The controller's own short ``<externalBaseUrl>/logs/<env_id>`` link, which 307-redirects to
    # the operator's real Headlamp container-logs deep link (D171). It is DERIVED here, never
    # configured on a consumer: the controller mints it from config it already requires plus a
    # route it owns, so nothing an operator sets can make a consumer's link and the route disagree.
    # Null exactly when ``controllerConfig.headlampLogsUrl`` is unset — i.e. when that redirect
    # would 404 — so a consumer renders the link iff it is present. It is always OUR route, never
    # the Headlamp URL itself: the long target stays server-side behind the redirect, which is the
    # whole point of D171. Not gated on env status: logs matter most for an unhealthy env.
    logs_url: str | None = None

    memory_limit: str  # k8s quantity, from the main-container YAML (D030)
    storage: Storage

    # dead-weight repo copies the controller detected on disk; [] when there are none
    dead_weight_copies: list[DeadWeightCopy] = Field(default_factory=list)

    created_at: datetime
    updated_at: datetime
    last_error: ErrorInfo | None = None
