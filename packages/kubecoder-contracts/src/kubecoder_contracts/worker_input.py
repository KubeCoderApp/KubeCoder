"""The worker input contract (mounted), non-HTTP half of surface ③.

The controller authors a per-env ConfigMap (this model, e.g. at
`/etc/kubecoder/env.json`) + pod-spec env vars; the worker reads them and does not
fetch from the controller (D003).

NOTE: the worker still **never clones** — the controller clones the repos itself onto the
ZFS share before composing the pod (D045). The `repo_dirs` field carries **only the
directory names of those already-cloned checkouts** so the worker knows which repos the
env was configured with; it is deliberately named `repo_dirs`, **not** `repos`, and
reintroduces no cloning. The worker's job is: wire github auth, run `setup`, render CLAUDE.md +
launch/resume Claude in `cwd`, and run the tunnel. (Refines worker.md R2 / D005.)
"""

from __future__ import annotations

from pydantic import Field

from ._base import CamelModel
from .environment import ExposedPort, GithubLevel, Port


class WorkerGithub(CamelModel):
    level: GithubLevel


class WorkerCodeTunnel(CamelModel):
    # Composed iff ``controllerConfig.codeTunnel.enabled`` (slice 171), and ``autoStart`` is that
    # same block's — deployment-wide, with no per-manifest and no per-profile override. The
    # controller always writes the field explicitly, so the wire default below only decides what a
    # block omitting the key decodes to here — the generated Go struct is a plain ``bool`` with no
    # ``UnmarshalJSON``, so the same omission decodes to ``false`` there.
    auto_start: bool = True
    tunnel_name: str


class WorkerSshd(CamelModel):
    """The sshd capability's half of the per-env ConfigMap (slice 170).

    The controller composes the block iff ``controllerConfig.sshd.enabled``; the worker renders
    ``sshd_config`` and ``authorized_keys`` from it and consults no ``~/.ssh``. Deployment-wide,
    so it is identical on every env and a change takes effect on the next roll like the rest of
    this file. The host identity is NOT here — it is a secret the controller pushes over surface ③.
    """

    port: int  # the IN-POD listener; the env's LoadBalancer Service maps 22 onto it
    # verbatim OpenSSH public-key lines from `controllerConfig.sshd.authorizedKeys` — the whole
    # user-auth story (pubkey only, no PAM, no passwords)
    authorized_keys: list[str]


class WorkerHttpsPort(CamelModel):
    """A port whose HTTPS the worker ends: the env's Service leads ``port`` to ``pod_port``, where
    the worker listens, and the worker passes plain HTTP on to the program on ``port``."""

    port: int  # the program's number in the pod, and the one the env is reached at
    pod_port: int  # the worker's own number in the pod, one of ``HTTPS_PORTS``


class WorkerKubeconfig(CamelModel):
    """One kubeconfig file the controller projected under ~/.kube, as the worker is told about it.

    Both fields come from the deployment's ``controllerConfig.kubeconfigs`` entry the projection
    was made from: the controller names no kubeconfig file and describes no cluster of its own
    (D217). ``description`` is rendered verbatim into the env's CLAUDE.md."""

    file: str  # the file's name under ~/.kube (a bare name, never a path)
    description: str  # what this file grants, in the deployment's own words


class WorkerPreamble(CamelModel):
    # Env-level free-text guidance the controller projects from `manifest.preamble.instructions`
    # (D147); the worker surfaces it through `kc env describe`, NOT through the rendered CLAUDE.md
    # (whose template carries no instruction slot). Empty ("") is the normal absent state — it
    # serializes to the Go-zero/omitted shape. Replaces the retired `facts`.
    instructions: str = ""


class InstructionSection(CamelModel):
    """One per-service/per-tool instruction block the controller projects into the env pod (D147).

    The controller emits one entry per in-use service/tool whose resolved `instructions` is
    non-empty; the worker surfaces them through `kc env describe`, rendering `name` as a heading
    and `instructions` as the body. Both fields are required — an entry with an empty name or body
    would render an empty section, so a section only exists when it has content.
    """

    name: str  # the section heading (the service/tool name)
    instructions: str  # the section body


class WorkerService(CamelModel):
    """One service sidecar the env's pod was composed with, and the ports it publishes.

    ``name`` is the catalog service's own name — the key the ``instructionSections`` entries are
    written under, never the container name a catalog entry may override it with.
    ``exposed_ports`` is the manifest's ``expose`` list resolved against that catalog entry's port
    types, in the :class:`ExposedPort` shape surface ① projects, so the pod's own picture of a
    service port and the env card's cannot differ in type or URL.
    """

    name: str
    exposed_ports: list[ExposedPort] = Field(default_factory=list)
    # The memory limit the service's container was composed with, as the pod carries the quantity
    # (e.g. "1Gi"): the catalog container's, or the manifest selector's `resources` override.
    memory_limit: str


class WorkerEnvConfig(CamelModel):
    """Content of the per-env ConfigMap the worker reads at startup.

    The controller writes it only immediately before creating the pod that mounts it, so it is the
    COMPOSE-TIME snapshot of what that pod holds: an edit to the repo's `.kubecoder/config.yaml`
    reaches it on the next bring-up and never behind a running pod's back.
    """

    env_id: str
    cwd: str  # relative to /work; Claude launches here (D041)
    # The one host the env is reached at, as `Endpoints.host` had it when this pod was composed —
    # the authority every URL below is built on — and null where the env had none then. Required, no
    # default: a defaulted null reads as "reached at nothing" from a compose that forgot to fill it.
    host: str | None
    # The env's DNS name (`<env-id>.<deployment dnsSuffix>`); null where the deployment configures
    # no suffix. Required, as `host` is.
    dns_name: str | None
    # The dev container's memory limit, verbatim from the profile the pod was composed with (a
    # Kubernetes quantity, e.g. "9Gi").
    memory_limit: str
    github: WorkerGithub
    # Composed iff the deployment enabled the tunnel (slice 171). Absence means the capability is
    # not composed — the worker runs neither the `retain-vscode-server` nor the `start-tunnel`
    # setup step and answers 409 capability-unavailable on the tunnel endpoints.
    code_tunnel: WorkerCodeTunnel | None = None
    # Absence means the capability is not composed — the worker answers 409 capability-unavailable
    # on both sshd routes and reports `state: disabled` on /status. Same reasoning as
    # `code_tunnel`'s optionality; the controller omits the block whenever `sshd` is disabled.
    sshd: WorkerSshd | None = None
    # The ports that ask for HTTPS (``sslOffload``), where the deployment has no HTTPS proxy to give
    # it. Empty where it has one, and where no port asks: the worker then answers 409
    # capability-unavailable on the certificate route and reports `state: disabled` on /status.
    https_ports: list[WorkerHttpsPort] = Field(default_factory=list)
    preamble: WorkerPreamble = Field(default_factory=WorkerPreamble)
    # Per-service/per-tool instruction blocks the controller projects from the resolved catalog
    # (D147): one entry per in-use service/tool whose `instructions` is non-empty, in a
    # controller-chosen deterministic order `kc env describe` renders in. Empty by default
    # (nothing to render); omitted on the wire when empty. wire: instructionSections
    instruction_sections: list[InstructionSection] = Field(default_factory=list)
    # The env's application ports as the POD was composed with them (the manifest's `ports`), each
    # carrying the URL its type — and, for an offloaded http port, its https link — derives,
    # in the :class:`Port` shape surface ① projects. Empty when the manifest declares none.
    ports: list[Port] = Field(default_factory=list)
    # The service sidecars the pod carries, in manifest order, with the ports each publishes.
    # Empty when the manifest declares no services.
    services: list[WorkerService] = Field(default_factory=list)
    packages: list[str] = Field(default_factory=list)  # apt packages installed before `setup`
    setup: list[str] = Field(default_factory=list)
    # Ordered repo directory names (relative to /work) of the already-cloned checkouts — the
    # primary repo's dir first, then each manifest extra repo in configured order. It is the
    # worker's `kc project` fan-out set outright, and the ordered start of its launch-cwd
    # discovery, which goes on to scan the work root for repos this list does not name
    # (D045: the controller clones, this only names the dirs).
    repo_dirs: list[str] = Field(default_factory=list)  # wire: repoDirs
    # The kubeconfig files the controller file-projected for this env (D085), in projection
    # order — one entry per file the pod actually carries under ~/.kube. The worker uses them
    # only to render the CLAUDE.md kubeconfig section (declarative, no fetch and no stat of
    # ~/.kube — D003), so an empty list means the deployment configured none and the section
    # is omitted entirely.
    kubeconfigs: list[WorkerKubeconfig] = Field(default_factory=list)
    # Present-flag: whether this env's pod carries the image builder (the manifest's
    # `imageBuilder` opt-in, resolved by the controller against the deployment's builder block).
    # The worker uses it only to decide whether the rendered CLAUDE.md teaches the `kaniko`
    # client — declarative, no fetch and no stat (D003).
    image_builder: bool = False
    # Present-flag: whether this env's pod carries fleet reach — the manifest's `fleetAdmin` opt-in
    # resolved by the controller against the adapter endpoint and bearer reference its deployment
    # was handed. True iff the dev container also carries the two adapter variables, so the worker
    # registers the adapter with Claude exactly where the credential to reach it exists — never off
    # the manifest key alone, and with no fetch and no stat (D003).
    fleet_admin: bool = False
    # Present-flag: whether this env's pod carries the Samba /work sidecar (D139). Deployment-wide
    # — the controller composes the sidecar into every env pod or into none — so it is identical
    # on every env of a deployment and says the sidecar is composed, not that it is up.
    samba: bool = False
    # The AppArmor profile this env's pod stamped on its dev container and tool sidecars — the
    # deployment's ``controllerConfig.sandboxAppArmorProfile`` as the POD was composed with it, so
    # a pod composed while the key was unset, or by a controller that predates it, reads None. The
    # worker builds a sandboxed headless session's box only where it is set (D003: no fetch, no
    # stat of its own confinement).
    sandbox_app_armor_profile: str | None = None
    control_port: int = 44555
