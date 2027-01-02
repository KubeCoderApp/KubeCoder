"""The `Environment` resource — the central object of surface ① (controller REST API), and the
payload of the state frames its streams push. One schema for reads *and* the pushed state, so a
field change moves both at once; the contract is docs/api/controller-api.md (the
`Environment` resource block).
"""

from __future__ import annotations

import re
from datetime import datetime
from enum import StrEnum

from pydantic import Field

from ._base import CamelModel
from .setup_status import SetupStatus
from .worker_api import SshdState, TunnelState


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


class EnvMode(StrEnum):
    """Which shape an environment's pod is composed from (D205).

    Two modes, and no third: an env is either running its own declared configuration or the
    constant floor. ``recovery`` is what a config fault costs — a pod that is still there, still
    reachable and still holding the checkout — instead of a dead environment or one silently
    pretending to be normal.
    """

    normal = "normal"  # composed from the env's own .kubecoder/config.yaml
    recovery = "recovery"  # composed from the constant floor, because that file was refused


class PortType(StrEnum):
    http = "http"
    https = "https"
    tcp = "tcp"
    udp = "udp"
    tcp_udp = "tcp/udp"


def port_type_l4_protocols(port_type: PortType) -> tuple[str, ...]:
    """The Kubernetes Service L4 protocols a ``PortType`` derives, in emission order.

    One ``PortType`` can occupy more than one L4 protocol: ``tcp/udp`` produces both a TCP and a
    UDP servicePort on its number, so it returns ``("TCP", "UDP")``; every other type maps to a
    single protocol (http/https/tcp → TCP, udp → UDP). The order is load-bearing — the controller's
    Service composer emits the ``<base>-tcp`` entry before ``<base>-udp``, so TCP precedes UDP here.

    Exported under the export-not-copy rule (D134): the manifest's port number/protocol-collision
    validator and the controller's Service composer share this ONE mapping rather than each
    restating the PortType → L4 expansion.
    """
    if port_type is PortType.udp:
        return ("UDP",)
    if port_type is PortType.tcp_udp:
        return ("TCP", "UDP")
    return ("TCP",)


# A run of ASCII digits, captured so `re.split` keeps it: the split alternates text, digits, text,
# … starting and ending with a (possibly empty) text chunk.
_DIGIT_RUN = re.compile(r"([0-9]+)")


def visible_name_key(label: str) -> tuple[tuple[str | int, ...], str]:
    """The sort key that orders environments by their **visible label** — the rename display name
    where one is set, else the env id — read the way an operator reads it: case-insensitively, with
    runs of digits compared as numbers, so ``aRepo`` sorts before ``Zed`` and ``env2`` before
    ``env10``. A prefix sorts before its extensions (``env`` < ``env2``), a digit run beside a
    non-digit falls back to the folded text (``env2`` < ``envx``), and labels equal after folding
    tie-break on the raw label, which makes the order total — no position depends on the order the
    input arrived in.

    The key takes the label rather than an :class:`Environment` because its users hold different
    things: the bot's env list an env, its capacity view a capacity row joined to a label map.

    Exported under the export-not-copy rule: every layer that orders environments by name shares
    this one comparison, so an env sits in the same place wherever it is listed or picked.

    Digit runs land on the odd positions of the chunk tuple and text on the even ones, so two keys
    only ever compare a number against a number."""
    chunks = _DIGIT_RUN.split(label)
    return tuple(int(c) if i % 2 else c.casefold() for i, c in enumerate(chunks)), label


class GithubLevel(StrEnum):
    none = "none"
    rw = "rw"


class DeadWeightKind(StrEnum):
    """What kind of dead-weight repo copy the controller detected."""

    shadowed = "shadowed"  # a per-env checkout left behind after the repo became shared
    orphaned = "orphaned"  # a shared clone left behind after the repo became non-shared


class DeadWeightCopy(CamelModel):
    """One dead-weight repo copy the controller detected on disk.

    The dead-weight detector's return element (`DeadWeightDetector.detect`), never carried on the
    `Environment`: the store turns the detected list into one `EnvIssue` warning plus
    `Environment.cleanup_pending`, and the repo cleanup service reads `kind` + `location` to remove
    each copy. On the wire only in that cleanup's reply — the copies it removed
    (`RepoCleanupResult.removed_copies`) and, on its `409`, those it left in place.
    """

    kind: DeadWeightKind
    repo: str  # free-form controller-authored display identity, rendered in the issue prose
    # The path under the env's `work/` (shadowed) or the clone's name under the project's `repos/`
    # (orphaned) — the locator the cleanup service consumes.
    location: str


class DeclaredRepo(CamelModel):
    """One repository an environment declares, and where its pod checks it out (slice 238).

    ``Environment.repos`` lists the primary repo first, then each ``.kubecoder/config.yaml``
    ``repos:`` extra in declared order. It is read off that file on every projection, so an extra
    added to it is listed before the restart that clones it. An environment the controller holds no
    readable file for — recovery mode (D205), no ``config.yaml`` (D060), or an invalid one — lists
    its primary repo alone.
    """

    # The clone URL: the controller's own for the primary repo, the manifest's as written for an
    # extra.
    url: str
    # The absolute in-pod checkout directory (`/work/<Name>`, `/work/<path>`) — never
    # `config.yaml`'s relative `path`. A shared repo's is where the pod mounts its clone.
    dir: str
    shared: bool  # mounted from the project's shared clone pool (D122); false for the primary
    ref: str | None  # the branch `config.yaml` names for it; null when it names none


class PodInfo(CamelModel):
    phase: str  # mirrors k8s pod phase
    ready: bool  # k8s pod Ready = AND of all containers
    node_name: str | None = None
    started_at: datetime | None = None
    restart_count: int = 0
    # Why the pod *involuntarily* restarted: the raw k8s reason token (OOMKilled / Error /
    # CrashLoopBackOff / Evicted) and the exit code of the instance that died. A reason with no exit
    # code is normal and does NOT mean none was reported: a container mid-backoff surfaces its
    # waiting reason and no code at all, and an involuntary termination need not carry one either.
    # Both are None on a clean pod. These are pod FACTS beside the count, not advisories: D165 binds
    # the one `issues` channel, and this pair is what a client reads to announce an involuntary
    # restart for the pod it names. The nested `PodRestart` advisory D165 retired stays retired.
    restart_reason: str | None = None
    restart_exit_code: int | None = None


class CodeTunnelCapability(CamelModel):
    """The env's VS Code tunnel, as surfaces ① and ② report it (slice 171).

    ``enabled`` is **deployment-wide** and mirrors ``controllerConfig.codeTunnel.enabled``, so it
    is identical on every environment in a snapshot and says a tunnel is *composed*, not that one
    is up — neither a repository nor a profile can ask for one. ``autoStart`` mirrors that same
    block's. ``state`` and ``url`` are worker-derived and gated on worker-status-cache presence, so
    every env of a deployment that composes no tunnel reads the resting ``inactive``, no ``url``.
    """

    enabled: bool
    auto_start: bool = False
    state: TunnelState = TunnelState.inactive  # inactive | starting | login_required | active
    # a link that 307-redirects (through the controller) to the vscode://
    # deep link, so it is tappable in clients like Telegram (D089)
    url: str | None = None


class CapacityExemptCapability(CamelModel):
    """Whether this env stands outside its node's environment count (slice 246): the admission
    gate leaves it out of the slot count and never refuses its start, restart or reset on that
    count, though a node with no cap configured still refuses it (D140).

    ``enabled`` is the manifest's ``capabilities.capacityExempt``, resolved at read time from the
    env's CURRENT on-disk manifest, as :class:`FleetAdminCapability`'s ask is — no deployment half.
    A manifest-less env (recovery, or a ``config.yaml`` absent or invalid) reads false: the file
    must be there for the env to be exempt.
    """

    enabled: bool


class EditorCapabilityState(StrEnum):
    """The env's web editor as surfaces ① and ② report it: the worker's own three states, and
    ``none`` for an env whose worker status the controller does not hold — a stopped env, a worker
    it cannot read, or one from before the editor, whose status fails the parse until its next
    start."""

    none = "none"
    starting = "starting"
    running = "running"
    failed = "failed"


class EditorCapability(CamelModel):
    """The env's web editor, VS Code's `code serve-web` behind the worker's gate.

    There is no ``enabled``: every environment of every deployment runs it. ``state``, ``address``
    and ``opens`` are worker-derived and gated on worker-status-cache presence and on the pod's
    address, so an env the controller holds no status for reads ``none`` with neither.
    ``base_path`` is fixed by the env id and is on every read, a stopped env's included. The
    editor's token is never on it: the token has a route of its own.

    Every field is required, with no default (D170): a defaulted ``none`` or null reads as "no
    editor here" from a construction that forgot to fill it.
    """

    state: EditorCapabilityState
    # "<pod IP>:<gate port>", the gate's port being the worker's own report; present iff `state` is
    # `running`
    address: str | None
    # /code/<env id> — the path the editor serves under, behind the gate
    base_path: str
    # the folder on disk the editor opens for a frame that names none, or the one
    # `.code-workspace` file at that folder's top level; present iff `state` is `running`
    opens: str | None


class FleetAdminCapability(CamelModel):
    """Whether the Claude in this env reaches the whole fleet through KubeCoder's north MCP
    adapter, rather than only its own env (slice 213).

    ``enabled`` is the **resolved** answer, not the repository's ask: the manifest's
    ``capabilities.fleetAdmin`` and the adapter reference this deployment was handed must both
    hold. An env that asked on a deployment that can hand it no adapter reads false here and
    carries the gap warning on ``issues`` instead (D199) — the two are mutually exclusive by
    construction. Resolved at read time from the CURRENT manifest and adapter reference, not read
    back off the running pod, so it runs ahead of the pod on either half: an ask turned on, or an
    adapter the deployment gains, after a pod was composed reads true here from the next read
    while that pod carries no adapter until its next roll — and the mirror case reads false over a
    pod still carrying one. A manifest-less env (recovery, or a ``config.yaml`` deleted or gone
    invalid after compose) reads false on :class:`GithubCapability`'s footing beside it: nothing
    records the grant its running pod was composed with (D045).
    """

    enabled: bool


class GithubCapability(CamelModel):
    level: GithubLevel


class SambaCapability(CamelModel):
    """Whether env pods carry the Samba `/work` sidecar (D170; the switch itself is D139).

    **Deployment-wide, not per-env**: the controller composes the sidecar into *every* env pod
    when the `controllerConfig.samba` block is present and into none when it is absent, so this
    flag is identical on every environment in a snapshot. It is not a per-env toggle, and no
    manifest can opt an env in or out. Consumers that render the SMB share (host from
    `Endpoints.host`, share fixed at `work`) gate on it so a samba-less deployment shows no
    share; they apply their own status/reachability gates on top — `enabled` says the sidecar is
    composed, not that it is up.
    """

    enabled: bool


class SshdCapability(CamelModel):
    """The env's SSH transport, as surfaces ① and ② report it (slice 170).

    ``enabled`` is **deployment-wide** and mirrors ``controllerConfig.sshd.enabled``, so it is
    identical on every environment in a snapshot and says the sshd is *composed*, not that it is
    up. ``state`` and ``url`` are worker-derived and gated on worker-status-cache presence exactly
    like :class:`CodeTunnelCapability`'s: an env the controller holds no status for reads
    ``disabled``. ``url`` is the controller's own ``ssh/open`` redirect, present iff ``state`` is
    ``running``, the env has an `Endpoints.host` and KubeCoder has an address of its own — never the
    raw ``vscode://`` deep link that route targets (D089).
    """

    enabled: bool
    state: SshdState = SshdState.disabled
    url: str | None = None


class Capabilities(CamelModel):
    capacity_exempt: CapacityExemptCapability
    code_tunnel: CodeTunnelCapability
    editor: EditorCapability
    fleet_admin: FleetAdminCapability
    github: GithubCapability
    samba: SambaCapability
    sshd: SshdCapability


class ExposedPort(CamelModel):
    port: int
    type: PortType
    url: str | None = None


class ServiceTermination(CamelModel):
    """The end of one run of a service's container, as the pod's own container status reports it.

    Each field is the status's own, verbatim, and null where the status carries none — never a
    synthesized cause. All three are required, with no default (D170): a defaulted null reads as
    "the pod reported none" from a construction that forgot to fill it.
    """

    reason: str | None  # the pod's token: OOMKilled | Error | Completed | ...
    exit_code: int | None
    finished_at: datetime | None  # the instant that run ended


class ServiceStatus(CamelModel):
    name: str
    state: str  # ready | ... (derived from the native sidecar)
    exposed_ports: list[ExposedPort] = Field(default_factory=list)
    # The most recent termination of the service's container, the only one a pod's status keeps.
    # Null when the container has not terminated since its pod was created, and for an env with no
    # pod. Required, no default (D170): a defaulted null reads as "never terminated" from a
    # construction that forgot to fill it.
    last_termination: ServiceTermination | None


class Port(CamelModel):
    name: str
    port: int
    type: PortType
    url: str | None = None


class Endpoints(CamelModel):
    # The one host the env is reached at, and the controller's own answer: its DNS name where the
    # deployment configures a suffix, else the IPv4 address its load balancer gave it, else null.
    # Every link and the share go by it. Required, no default (D170): a defaulted null reads as
    # "reached at nothing" from a construction that forgot to fill it.
    host: str | None
    # the env's DNS name; null where the deployment configures no suffix. Required, as `host` is.
    dns_name: str | None
    # explicit alias: to_camel would yield "loadBalancerIp", but the wire key is
    # "loadBalancerIP" (controller-api.md). Held for the env's lifetime, even stopped.
    load_balancer_ip: str | None = Field(default=None, alias="loadBalancerIP")


class Storage(CamelModel):
    env_folder: str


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
    noise. `detail` omitted is equally normal — a title-only entry is valid, and it is what
    a producer with nothing actionable to add files: both prose fields are **curated
    operator-facing text**, so an exception repr or a raw Kubernetes token belongs in
    neither (#268).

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
    # The name of the client that manages this env (slice 250): the principal of the create call
    # that asked for it, set then and never changed; null when no client does. Required, no default
    # (D170): a defaulted null reads as "unmanaged" from a construction that forgot to fill it.
    managed_by: str | None
    repo: str  # owner/Name — the create reference
    ref: str | None = None  # branch from the manifest (D027), not a create input
    # Every repo the environment declares, the primary first — present in every status.
    repos: list[DeclaredRepo]
    profile: str
    status: EnvStatus
    status_reason: str | None = None
    # THE ENVIRONMENT'S MODE (D205) — durable declared state, written by bring-up from its own
    # outcome and by nothing else, so it survives a stop and every op transition and is left only
    # by a successful normal bring-up. A `recovery` env's pod is the constant floor: the refusal
    # behind it rides the `issues` channel (D165 binds that channel, so there is no second prose
    # field for it), and the env projects no services, no ports, `repos` naming the primary alone
    # and `github: none` whatever the file on disk says. Consumers branch on THIS, never on issue
    # prose.
    mode: EnvMode

    pod: PodInfo | None = None  # null while stopped/deleting
    # advisory setup status, the SAME SetupStatus shape as WorkerStatus.setup (D-1); absent
    # when there is no setup status (a stopped env / before the worker has written it)
    setup: SetupStatus | None = None
    # Is the env's advisory setup sequence still running? The controller's projection of the
    # worker's `WorkerStatus.setupFinal` claim, gated on worker-status-cache presence like the blob
    # above it — an env the controller holds no status for answers `false`, never a stale `true`.
    # NOT derivable from `setup.overall`, which reads `succeeded` in every gap between one step's
    # outcome and the next step being appended; that gap is why the worker carries finality as a
    # field of its own. Required, no default: a defaulted `false` reports a finished setup from a
    # construction that forgot to fill it, and leaves the suite green.
    setup_running: bool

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
    # The controller's own short ``/logs/<env_id>`` link, which 307-redirects to the operator's real
    # Headlamp container-logs deep link (D171). It is DERIVED here, never configured on a consumer:
    # the controller mints it from its own address plus a route it owns, so nothing an operator sets
    # can make a consumer's link and the route disagree. Null exactly when
    # ``controllerConfig.headlampLogsUrl`` is unset — i.e. when that redirect would 404 — or
    # KubeCoder has no address of its own, so a consumer renders the link iff it is present. It is
    # always OUR route, never the Headlamp URL itself: the long target stays server-side behind the
    # redirect, which is the whole point of D171. Not gated on env status: logs matter most for an
    # unhealthy env.
    logs_url: str | None = None

    memory_limit: str  # k8s quantity, from the main-container YAML (D030)
    storage: Storage

    created_at: datetime
    updated_at: datetime
    # When the environment was last used (slice 243). While the controller's live worker status
    # says it is in use — a window or SSH session connected, or a Claude turn running — the instant
    # this projection was assembled; otherwise the newest use the controller has recorded in the
    # env's metadata record, which is all a stopped env has. Null when nothing is recorded yet.
    # Required, no default (D170): a defaulted null reads as "never used" from a construction that
    # forgot to fill it.
    last_env_activity: datetime | None
