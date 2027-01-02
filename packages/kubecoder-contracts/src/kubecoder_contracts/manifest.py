"""The repo-owned manifest: `.kubecoder/config.yaml` (D038).

This is the source of truth for an environment's *shape*. The controller reads it
from the on-disk checkout on every (re)constitution (it clones the repos itself and
reconciles services + the pod from this file). Authoring keys are plain/lowercase, so
this model uses field names directly; only multi-word keys are aliased (`workingDir`,
`sslOffload`, `homeOverlays`).
"""

from __future__ import annotations

import re
from pathlib import PurePosixPath
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, model_validator

from .environment import GithubLevel, PortType, port_type_l4_protocols

# RFC 1123 DNS label: lowercase alphanumeric + `-`, start/end alphanumeric, <=63 chars.
# A tool `name` is both the cexec selector and the pod container name (D078), so it must
# be a valid Kubernetes container name.
_DNS_LABEL = re.compile(r"^[a-z0-9]([-a-z0-9]*[a-z0-9])?$")

# Pragmatic Kubernetes quantity for a `/dev/shm` `emptyDir` sizeLimit (D-S3): a positive
# number (integer or decimal) optionally followed by a binary-SI (Ki/Mi/Gi/Ti) or decimal-SI
# (k/M/G/T) suffix (e.g. `512Mi`, `1Gi`, `1.5Gi`, `2G`, `134217728`). Biased toward accepting
# common values — a fractional quantity like `1.5Gi` is well-formed to k8s admission, so this
# parse check must not be stricter than the spec. The `> 0` check is enforced separately by
# parsing the captured numeric part as a float (this pattern alone still matches `0`/`0.0`).
_SHM_QUANTITY = re.compile(r"^(?P<value>\d+(?:\.\d+)?)(Ki|Mi|Gi|Ti|k|M|G|T)?$")

# A url scheme prefix (`https://`, `ssh://`, `git://`, `file://`, ...). Used only to split the
# authority off a url so the *path* is what the clone folder is derived from.
_URL_SCHEME = re.compile(r"^[A-Za-z][A-Za-z0-9+.\-]*://")

# A derived segment that is not a usable folder name. `.`/`..` matter most: a url ending in
# `/..` would otherwise derive `..` and be joined onto the env work root unchecked.
_UNUSABLE_FOLDER_NAMES = frozenset({"", ".", ".."})

# A POSIX environment-variable name: a leading letter or underscore, then letters, digits and
# underscores. Requiring a leading character rejects the empty/blank name by construction, so
# there is no separate blank rule.
_ENV_VAR_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")

# The env-var name prefix KubeCoder reserves for its own variables (D106). A naming *rule*, not an
# enumeration of today's members: a `KUBECODER_*` var minted later is reserved without editing this
# file, which an explicit list of the current members would not achieve.
PLATFORM_ENV_PREFIX = "KUBECODER_"

# The env-var names WITHOUT the reserved prefix that the platform itself sets on an env pod's dev
# container. These are the third-party names D106 exempts from the prefix rule — they are named by
# the tool that reads them, not by KubeCoder — so they cannot be derived and must be listed.
#
# The authority this set tracks is the controller's `PodComposer._dev_env`, a closed literal of
# everything the platform projects onto that container. Contracts is the lower layer and cannot
# import the controller, so the tie cannot hold by construction and must be enforced by a
# controller-side test instead. A manifest's OWN `secrets` keys are author-chosen names, NOT
# platform-owned, and are deliberately absent.
PLATFORM_ENV_NAMES = frozenset(
    {
        "HOME",
        "TZ",
        "PATH",
        "GH_TOKEN",
        "VSCODE_CLI_DATA_DIR",
        "VSCODE_CLI_USE_FILE_KEYCHAIN",
        "VSCODE_CLI_DISABLE_KEYCHAIN_ENCRYPT",
    }
)

# The port numbers KubeCoder keeps for what it runs itself in an environment's pod, where every
# container shares one network namespace (D134). A range and not the numbers in use today, so the
# next listener of KubeCoder's own is covered by taking a number in here.
RESERVED_PORTS = range(44500, 44600)

# The part of ``RESERVED_PORTS`` that the worker ends the HTTPS of a repository's ports on, one
# number each (:class:`~kubecoder_contracts.worker_input.WorkerHttpsPort`). What KubeCoder runs in
# the pod itself takes its numbers below.
HTTPS_PORTS = range(44560, RESERVED_PORTS.stop)


def is_platform_env_name(name: str) -> bool:
    """Whether `name` is an env-var name the platform owns, which an author may not declare.

    Exported publicly so that every layer needing the rule shares ONE definition instead of a
    hardcoded copy — the manifest `env` validator below and the controller's profile-level `env`
    guard. Exact-case, because environment-variable names are case-sensitive: `home` is
    not `HOME` and is accepted.
    """
    return name in PLATFORM_ENV_NAMES or name.startswith(PLATFORM_ENV_PREFIX)


def is_valid_env_var_name(name: str) -> bool:
    """Whether `name` is a well-formed POSIX environment-variable name.

    The sibling of :func:`is_platform_env_name`, public for the same reason: the two `env`
    authoring levels are validated in two projects (this module's `Manifest._validate_env` for
    the manifest level, the controller's startup guard for the profile level), and a second copy
    of the pattern in the second caller is exactly the drift the shared definition prevents.
    Blank and empty names are subsumed — the pattern requires a leading letter or `_`, so there
    is no separate blank rule to keep in step either.
    """
    return _ENV_VAR_NAME.fullmatch(name) is not None


def is_valid_home_overlay(name: str) -> bool:
    """Whether `name` names a single direct child directory of the env home: not empty or blank,
    not absolute, not containing a path separator (a Linux home -> only `/`; a backslash is a legal
    filename char), and not a traversal/non-child segment (`.` or `..`). Leading-dot names like
    `.gradle` are accepted, and nothing is trimmed.

    Public for the reason :func:`is_valid_env_var_name` is: a home overlay is authored at two
    levels, validated in two projects — this module's `Manifest._validate_home_overlays` for the
    manifest level, the controller's startup guard for the profile level — and one definition
    keeps them from drifting.
    """
    return bool(name.strip()) and "/" not in name and name not in (".", "..")


def _derive_clone_folder(url: str) -> str | None:
    """The folder `git clone <url>` would create, or None when the url carries no usable one.

    A general git-clone naming rule — the url's last path segment, trailing `/` ignored and a
    `.git` suffix stripped, **case preserved**. Deliberately NOT built on the controller's
    `gitclient.repo_slug` (lowercases + DNS-slugifies to the shared-pool dedup slug, D122) or
    `gitclient.parse_github_repo` (GitHub-HTTPS-only): an ordinary extra repo's url is
    unconstrained, and either would respectively mangle the folder name or narrow the accepted
    url set. Pure and cheap — the manifest is re-parsed on every reconciliation.
    """
    candidate = url.strip().rstrip("/")
    scheme = _URL_SCHEME.match(candidate)
    if scheme:
        # scheme://[user@]host[:port]/<path> — the authority is never part of the path, so a
        # host-only url has nothing to derive from.
        _authority, separator, path = candidate[scheme.end() :].partition("/")
        candidate = path if separator else ""
    else:
        # scp-like `[user@]host:<path>` (git's own rule: a ':' before any '/'). A plain local
        # path is left alone.
        host, separator, path = candidate.partition(":")
        if separator and "/" not in host:
            candidate = path
    segment = candidate.rsplit("/", 1)[-1]
    if segment.endswith(".git"):
        segment = segment[: -len(".git")]
    return None if segment in _UNUSABLE_FOLDER_NAMES else segment


def _reject_unsafe_landing_path(value: str, what: str) -> None:
    """Raise if `value` is not a safe filesystem-landing relative path (D134).

    `ExtraRepo.path` and `Manifest.cwd` are both joined onto the env's storage root by the
    root-running controller before it clones / launches, so each must be a non-blank, non-absolute,
    traversal-free relative path — else the clone/launch escapes the env tree. A MULTI-SEGMENT path
    (`lib/vendor`) IS allowed: this deliberately diverges from the single-component `home_overlays`
    rule (`_validate_home_overlays`) because these keys land a nested checkout / launch dir, not a
    home overlay. ONE rule for both keys, so the two filesystem-landing keys carry one traversal
    rule and one message shape. The value is validated AS AUTHORED — never trimmed or normalized; a
    backslash is a legal Linux filename char (only `/` is a separator), matching `home_overlays`.
    """
    segments = value.split("/")
    if (
        not value.strip()
        or value.startswith("/")
        or any(segment in (".", "..") for segment in segments)
    ):
        raise ValueError(
            f"{what} {value!r} must be a non-empty relative path with no '.' or '..' segment "
            "(not absolute, no traversal); a multi-segment path like 'lib/vendor' is allowed"
        )


def _require_memory_limit(resources: dict[str, Any], what: str) -> None:
    limits = resources.get("limits")
    memory = limits.get("memory") if isinstance(limits, dict) else None
    if not memory or (isinstance(memory, str) and not memory.strip()):
        raise ValueError(
            f"{what} must declare resources.limits.memory "
            "(author-supplied images run on the shared tainted node — D044/D078)"
        )


def _reject_unusable_port(port: int, what: str) -> None:
    """Raise if `port` is no 1-65535 Kubernetes port number, or one of KubeCoder's own (D134).

    Every port number a manifest authors — `ManifestPort.port` and each `expose` entry on a
    service / toolchain selector — reaches a Kubernetes containerPort/servicePort, where a value
    outside 1-65535 fails at pod/Service admission. This pre-empts that with a crisp parse-time
    error naming the offending number. One in `RESERVED_PORTS` would pass admission and publish
    KubeCoder's own listener in place of the repository's program.
    """
    if not 1 <= port <= 65535:
        raise ValueError(f"{what} {port} is out of range (a port number must be 1-65535)")
    if port in RESERVED_PORTS:
        raise ValueError(
            f"{what} {port} is in KubeCoder's own range "
            f"({RESERVED_PORTS[0]}-{RESERVED_PORTS[-1]}); use another port number"
        )


class ManifestBase(BaseModel):
    model_config = ConfigDict(extra="forbid", populate_by_name=True)


class ExtraRepo(ManifestBase):
    url: str
    # Cloned into /work/<path>. OPTIONAL to author: an omitted `path` is derived from `url` by
    # git-clone convention in `_default_path` below, which runs BEFORE field validation — so on
    # the parsed model `path` is always a resolved `str`, never None, and every consumer (clone
    # destination, repoDirs, shared mounts) sees the effective path with no change.
    path: str
    ref: str | None = None
    # mount from the shared clone pool instead of a per-env checkout; single word -> no alias
    # (cf. `tools`); controller-consumed only, not projected to the worker
    shared: bool = False

    @model_validator(mode="before")
    @classmethod
    def _default_path(cls, data: Any) -> Any:
        # `mode="before"` is load-bearing, not incidental: the default must materialize ahead of
        # field/shape validation so a validator added later to `path` sees the EFFECTIVE
        # (derived-or-explicit) value rather than an absent one.
        if not isinstance(data, dict) or data.get("path") is not None:
            return data  # an authored path always wins — never overridden, rewritten, normalized
        url = data.get("url")
        if not isinstance(url, str):
            return data  # let field validation report the missing/ill-typed `url`
        derived = _derive_clone_folder(url)
        if derived is None:
            raise ValueError(
                f"repo url {url!r} has no path to derive a checkout folder from — give the "
                "entry an explicit `path` (an omitted one defaults to the folder "
                "`git clone <url>` would create)"
            )
        return {**data, "path": derived}

    @model_validator(mode="after")
    def _validate_path(self) -> ExtraRepo:
        # `path` is always a resolved str here (`_default_path` filled a derived one when omitted),
        # so this validates the EFFECTIVE path. A derived path is a single url segment that
        # `_UNUSABLE_FOLDER_NAMES` already cleared of ''/'.'/'..', so in practice the rule only ever
        # fires on an AUTHORED value — but it is not special-cased; the same rule holds for both.
        _reject_unsafe_landing_path(self.path, "repo path")
        return self


class ServiceSelector(ManifestBase):
    use: str  # catalog service name
    expose: list[int] = Field(default_factory=list)  # ports opted into the LB Service
    # The `ToolchainSelector.resources` override, under the same rules: laid over the catalog
    # container's, `limits` and `requests` key by key; absent (None) keeps the catalog's block.
    resources: dict[str, Any] | None = None

    @model_validator(mode="after")
    def _validate_expose(self) -> ServiceSelector:
        # Every exposed port reaches the composed Service unfiltered, so a bad number fails late at
        # admission unless it is rejected here (D134).
        for port in self.expose:
            _reject_unusable_port(port, f"service {self.use!r} exposed port")
        if self.resources is not None:
            _require_memory_limit(self.resources, f"service {self.use!r}")
        return self


class ToolchainSelector(ManifestBase):
    """Selects a curated catalog toolchain by name, mirroring `ServiceSelector` (slice 054).

    A `tools` entry may be this selector instead of an inline `ManifestTool`. Like the service
    selector it carries `use`, `expose` and an optional `resources` override; the catalog (the
    toolchain's container/overlays) is the controller's config. The effective container name is
    `use` (it becomes a pod container name like an inline tool's `name`). `use` is a bare `str`
    with NO DNS-1123/format validation — mirroring `ServiceSelector`, an unknown/invalid `use` is
    the controller's catalog-resolution concern, so a DNS check here would be redundant and diverge
    from the selector it mirrors.
    """

    use: str  # catalog toolchain name; effective container name
    expose: list[int] = Field(default_factory=list)  # ports opted into the LB Service
    # A raw k8s resources block the controller lays over the catalog container's, `limits` and
    # `requests` key by key, so one repo can raise (or lower) its sidecar's ceiling. Absent (None)
    # keeps the catalog's block. Unbounded, like an inline tool's.
    resources: dict[str, Any] | None = None

    @model_validator(mode="after")
    def _validate_expose(self) -> ToolchainSelector:
        # Every exposed port reaches the composed Service unfiltered, so a bad number fails late at
        # admission unless it is rejected here (D134).
        for port in self.expose:
            _reject_unusable_port(port, f"toolchain {self.use!r} exposed port")
        if self.resources is not None:
            _require_memory_limit(self.resources, f"toolchain {self.use!r}")
        return self


class ManifestCapabilities(ManifestBase):
    """The env's capability block: KubeCoder's own built-ins — the ``github`` level and the
    ``fleetAdmin`` and ``capacityExempt`` switches — plus the deployment's kubeconfig grants, which
    are free-form keys (D085).

    A grant is named by a ``controllerConfig.kubeconfigs`` entry, so the admissible name set is
    the DEPLOYMENT's and lives somewhere this package cannot see. Hence ``extra="allow"`` here —
    the one manifest model that is not closed — and the controller refuses a name its own config
    does not declare, listing what it does declare. A grant is tri-state exactly as it reads: an
    absent key inherits the deployment's default for that grant, an explicit true/false forces it,
    which is why a non-boolean value is refused rather than coerced.

    A built-in is a DECLARED field here, and that is what separates the two kinds: the field set
    below is what the controller reserves against grant names (``_RESERVED_GRANT_NAMES``), so no
    deployment can declare a ``kubeconfigs`` grant named after one (``fleet_admin`` included —
    ``populate_by_name`` makes it the same field as ``fleetAdmin``), and no built-in ever reaches
    :attr:`grants`."""

    model_config = ConfigDict(extra="allow")

    github: GithubLevel = GithubLevel.none
    # Opt-in to KubeCoder's north MCP adapter: the Claude in this env acts on the whole fleet, not
    # only on its own env (slice 213). Boolean and off by default — the ask is half the switch, the
    # deployment's ability to provide the adapter is the other half, and the controller resolves
    # the pair (an env asking on a deployment that cannot provide starts anyway, warned — D199).
    fleet_admin: bool = Field(default=False, alias="fleetAdmin")
    # The env holds no slot under its node's `maxEnvironments` (slice 246): the admission gate
    # leaves it out of the count and admits its start, restart and reset at a full node. Read off
    # the env's checkout, so a create — gated before the repo is cloned — still counts.
    capacity_exempt: bool = Field(default=False, alias="capacityExempt")

    @property
    def grants(self) -> dict[str, bool]:
        """The env's explicitly authored grants, by name — every key but the built-in fields."""
        return dict(self.__pydantic_extra__ or {})

    @model_validator(mode="after")
    def _validate_grants(self) -> ManifestCapabilities:
        for name, value in (self.__pydantic_extra__ or {}).items():
            if not isinstance(value, bool):
                raise ValueError(
                    f"capability {name!r} must be true or false (it is a grant this deployment's "
                    "kubeconfigs declare)"
                )
        return self


class ManifestPort(ManifestBase):
    name: str
    port: int
    type: PortType = PortType.http
    # The port asks for HTTPS (D086), while its program speaks plain HTTP: the deployment's HTTPS
    # proxy ends the TLS, under `<name>.<env-id>.<dnsSuffix>`, or the env's worker where there is
    # no proxy, on the env's own address. Only valid on a `type: http` port (`type: https` already
    # means the app serves its own TLS — D084). Multi-word camelCase authoring key (cf.
    # `workingDir`, `homeOverlays`).
    ssl_offload: bool = Field(default=False, alias="sslOffload")

    @model_validator(mode="after")
    def _validate_port(self) -> ManifestPort:
        # The port name becomes its public subdomain when offloaded and its k8s servicePort
        # name, so it must be a valid RFC 1123 DNS label for ALL ports (regardless of type or
        # whether offload is requested). The module-level `_DNS_LABEL` regex rejects empty or
        # malformed labels; the separate `len > 63` clause enforces the <=63-char max (the regex
        # is unbounded). Same two-part check as `ManifestTool._validate_tool`.
        if not _DNS_LABEL.fullmatch(self.name) or len(self.name) > 63:
            raise ValueError(
                f"port name {self.name!r} is not a valid RFC 1123 DNS label "
                "(lowercase alphanumeric and '-', must start/end alphanumeric, <=63 chars)"
            )
        _reject_unusable_port(self.port, f"port {self.name!r}")
        if self.ssl_offload and self.type is not PortType.http:
            raise ValueError(
                f"port {self.name!r} requests sslOffload but is type {self.type.value!r}; "
                "edge offload is only valid on a 'http' port "
                "('https' already means the app serves its own TLS — D084)"
            )
        return self


class Preamble(ManifestBase):
    # Free-text guidance surfaced in the env pod by `kc env describe` to teach the agent what this
    # environment can do (D147) — never written into the rendered CLAUDE.md. Static text — no
    # parameterization/templating. Empty ("") = nothing surfaced. Single-word authoring key -> no
    # alias. Replaces the retired `facts`.
    instructions: str = ""


class ManifestEnv(ManifestBase):
    """A plain, non-secret name/value env var for the env pod's dev container.

    Same shape and same rationale as `ManifestToolEnv` below: `name`/`value` only, both required.
    Because `ManifestBase` is `extra="forbid"`, a `valueFrom` (or any other) key is rejected as an
    unknown key, so this surface carries no secret refs — secret material keeps its own path via
    `manifest.secrets` -> `secretKeyRef`. An empty-string `value` is legal (a meaningful env
    value); an empty `name` is not, and is rejected by `Manifest._validate_env`.
    """

    name: str
    value: str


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
    dev container and serving `cexec`'s exec socket. The container command is the controller's to
    author — it is the exec daemon — so this model carries no `command`/`args`/`tty`: a manifest
    declaring one is a validation error, not a silently ignored key. `resources` is an opaque k8s
    mapping the controller consumes raw — only the required `limits.memory` presence is enforced
    here.
    """

    name: str  # the cexec selector + pod container name; RFC 1123 DNS label
    image: str
    working_dir: str | None = Field(default=None, alias="workingDir")
    env: list[ManifestToolEnv] = Field(default_factory=list)
    resources: dict[str, Any]  # raw k8s resources block; required to carry limits.memory
    # An argv exec-prefix the worker's `cexec` prepends to this tool's remote command (D-S3):
    # `argv[0]` is an executable path IN THE TARGET TOOL IMAGE and is NOT sourced. Contracts
    # only declares the argv-prefix shape — no sourcing / shell-operator (`.`, `&&`, `;`)
    # behaviour is modeled here; the worker owns the render. Absent (None) means "no wrapper".
    activation_wrapper: list[str] | None = Field(default=None, alias="activationWrapper")
    # A Kubernetes quantity string used later as the `emptyDir` `sizeLimit` for the tool's
    # `/dev/shm` (Chromium/Playwright outgrow the 64 MB default). Absent (None) means the
    # platform default (no oversized mount).
    shm_size: str | None = Field(default=None, alias="shmSize")
    # Free-text guidance surfaced in the env pod by `kc env describe` so the agent knows what this
    # tool does (D147) — never written into the rendered CLAUDE.md. A repo-defined tool carries its
    # own instructions (no catalog entry to inherit from). Static text — no parameterization. Empty
    # ("") = nothing surfaced; single word -> no alias.
    instructions: str = ""

    @model_validator(mode="after")
    def _validate_tool(self) -> ManifestTool:
        if not _DNS_LABEL.fullmatch(self.name) or len(self.name) > 63:
            raise ValueError(
                f"tool name {self.name!r} is not a valid RFC 1123 DNS label "
                "(lowercase alphanumeric and '-', must start/end alphanumeric, <=63 chars)"
            )
        _require_memory_limit(self.resources, f"tool {self.name!r}")
        if self.shm_size is not None:
            # If present, the /dev/shm size must be a well-formed, positive Kubernetes quantity
            # so a bad value fails at parse rather than at pod admission (as with limits.memory).
            match = _SHM_QUANTITY.fullmatch(self.shm_size)
            if match is None or float(match.group("value")) <= 0:
                raise ValueError(
                    f"tool {self.name!r} shmSize {self.shm_size!r} is not a positive Kubernetes "
                    "quantity (a number optionally suffixed Ki/Mi/Gi/Ti or k/M/G/T, e.g. '512Mi')"
                )
        if self.activation_wrapper is not None:
            # A set-but-empty wrapper is a manifest error, not a synonym for absent (= None):
            # reject an empty list and a blank/whitespace-only argv[0]. argv[0] is an executable
            # in the target image; the "exists / is executable" check is the worker's runtime
            # preflight, so validation here stops at the first element.
            if not self.activation_wrapper or not self.activation_wrapper[0].strip():
                raise ValueError(
                    f"tool {self.name!r} activationWrapper must be a non-empty argv whose first "
                    "element (the executable path in the target image) is not blank"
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
    # Each entry is either an inline tool sidecar (D078) or a `{use, expose}` selector naming a
    # catalog toolchain (slice 054). The two object forms discriminate structurally — ManifestBase
    # is `extra="forbid"` and their required fields are mutually exclusive (a selector dict fails
    # ManifestTool on missing `name`/`image` and forbidden `use`; an inline dict fails
    # ToolchainSelector on forbidden `name`/`image`), so the smart union needs no tag field. No
    # bare-string shorthand (unlike `services`): the inline form is a full object, so a string would
    # be unclear.
    tools: list[ManifestTool | ToolchainSelector] = Field(default_factory=list)
    # Opt in to the per-environment image builder: the env pod gains a builder sidecar the dev
    # container reaches with the `kaniko` client. Both halves must hold for a builder to exist —
    # this key says the environment WANTS one, the deployment's chart block says the deployment
    # CAN build; the key alone is the same "no image builder" story as no key at all.
    image_builder: bool = Field(default=False, alias="imageBuilder")
    # Plain, non-secret env vars for the env pod's dev container — the repo-authored level of the
    # surface. Everything beyond validating THIS level is the controller's: projecting the values
    # onto the container, and merging them with the setup-wide profile-level `env` (on a name
    # declared at both levels, the manifest value is the one that wins). Single-word authoring
    # key -> no alias (cf. `preamble` / `secrets` / `packages`).
    env: list[ManifestEnv] = Field(default_factory=list)
    secrets: dict[str, str] = Field(default_factory=dict)  # ENV_VAR_NAME -> catalog name
    # Catalog keys delivered as the files `/run/secrets/<key>` rather than as env vars.
    secret_files: list[str] = Field(default_factory=list, alias="secretFiles")
    packages: list[str] = Field(default_factory=list)  # apt packages installed before `setup`
    setup: list[str] = Field(default_factory=list)  # hooks run after clone, in cwd
    preamble: Preamble = Field(default_factory=Preamble)
    ports: list[ManifestPort] = Field(default_factory=list)
    # Extra direct-child directories of the env home to persist per-env, unioned with the
    # controller's built-in list, the profile's and the selected toolchains' (D096). Each entry is
    # a single home-relative directory name; the dedup/union is the controller's job — the
    # contract only validates.
    home_overlays: list[str] = Field(default_factory=list, alias="homeOverlays")

    @model_validator(mode="after")
    def _validate_home_overlays(self) -> Manifest:
        # Each overlay must name a single direct child directory of the env home
        # (`is_valid_home_overlay`). No dedup — that is the controller's union. Single ValueError
        # per bad entry naming the offending value, matching the `_validate_tool` /
        # `_validate_port` style.
        for overlay in self.home_overlays:
            if not is_valid_home_overlay(overlay):
                raise ValueError(
                    f"home overlay {overlay!r} must be a single home-relative directory name "
                    "(not absolute, not containing '/', not '.' or '..', not empty/blank)"
                )
        return self

    @model_validator(mode="after")
    def _validate_cwd(self) -> Manifest:
        # `cwd` lands the session launch / `setup` dir under /work by the same root-running
        # controller as an extra repo's path, so it takes the SAME traversal rule (one rule, one
        # message shape). Absent (None) stays valid — it means "default to the repo's own directory
        # name"; an empty or blank STRING is not absent and is rejected.
        if self.cwd is not None:
            _reject_unsafe_landing_path(self.cwd, "cwd")
        return self

    @model_validator(mode="after")
    def _validate_repo_paths(self) -> Manifest:
        # Every repo (shared or ordinary) clones into a distinct `work/<path>`, so two landing the
        # same path would clobber each other. Compared AS A POSIX PATH, not as a string: the value
        # is kept as authored and never normalized, so `'Lib'` and `'Lib/'` are two spellings of the
        # one directory — the same comparison the controller's `is_primary_checkout_dir` makes for
        # the primary-vs-extras case. Only the comparison normalizes; `path` stays verbatim, and the
        # message names the offending path as authored. Compared on the EFFECTIVE path —
        # `_default_path` (mode="before") has already materialized any derived path by the time this
        # after-validator runs, so authored and derived paths participate alike. Case-sensitive,
        # like the filesystem it decides about.
        seen: set[PurePosixPath] = set()
        for repo in self.repos:
            landing = PurePosixPath(repo.path)
            if landing in seen:
                raise ValueError(f"duplicate repo path {repo.path!r}")
            seen.add(landing)
        return self

    @model_validator(mode="after")
    def _validate_tool_names(self) -> Manifest:
        # Both tools and services become container names in the same pod (D078), so tool names
        # must be unique among tools AND must not collide with any declared service name. A
        # `tools` entry's effective name is `tool.name` for an inline ManifestTool and
        # `selector.use` for a ToolchainSelector (slice 054) — both forms share this namespace.
        def effective_name(entry: ManifestTool | ToolchainSelector) -> str:
            return entry.use if isinstance(entry, ToolchainSelector) else entry.name

        seen: set[str] = set()
        for entry in self.tools:
            name = effective_name(entry)
            if name in seen:
                raise ValueError(f"duplicate tool name {name!r}")
            seen.add(name)
        service_names = {
            service.use if isinstance(service, ServiceSelector) else service
            for service in self.services
        }
        for entry in self.tools:
            name = effective_name(entry)
            if name in service_names:
                raise ValueError(f"tool name {name!r} collides with a declared service name")
        return self

    @model_validator(mode="after")
    def _validate_service_names(self) -> Manifest:
        # A service is declared once. Its effective name is the bare string (string form) or
        # `ServiceSelector.use` (object form) — the same name `_validate_tool_names` compares tools
        # against. Two entries resolving to one name would compose one duplicate pod container and
        # Service selector, so the duplicate fails at parse rather than at admission.
        seen: set[str] = set()
        for service in self.services:
            name = service.use if isinstance(service, ServiceSelector) else service
            if name in seen:
                raise ValueError(f"duplicate service name {name!r}")
            seen.add(name)
        return self

    @model_validator(mode="after")
    def _validate_port_names(self) -> Manifest:
        # Port names are unique among ports only (each offloaded name resolves to a distinct
        # `<name>.<env-id>.<dnsSuffix>` hostname, and k8s requires servicePort names unique within a
        # Service). Ports share a namespace only with each other — NOT with tool/service names,
        # which are pod container names (D078) — so this is independent of `_validate_tool_names`.
        seen: set[str] = set()
        for port in self.ports:
            if port.name in seen:
                raise ValueError(f"duplicate port name {port.name!r}")
            seen.add(port.name)
        return self

    @model_validator(mode="after")
    def _validate_port_protocols(self) -> Manifest:
        # Two ports deriving the same Kubernetes Service port — same number AND an overlapping L4
        # protocol — collide at Service admission (a servicePort is keyed by number + protocol).
        # `tcp/udp` occupies BOTH protocols on its number, so it collides with a `tcp` OR a `udp`
        # entry on the same number; `tcp` + `udp` on one number is legal. Uses the exported
        # `port_type_l4_protocols` mapping so this and the controller's Service composer expand a
        # PortType the same way (D134). Scope is `manifest.ports` only — an `expose` number's type
        # is the controller's catalog, unresolvable here. `_validate_port` has already range- and
        # name-checked each entry by the time this after-validator runs.
        seen: set[tuple[int, str]] = set()
        for port in self.ports:
            for protocol in port_type_l4_protocols(port.type):
                if (port.port, protocol) in seen:
                    raise ValueError(
                        f"port number {port.port} is declared more than once on L4 protocol "
                        f"{protocol!r} (two ports would derive the same Kubernetes Service port)"
                    )
                seen.add((port.port, protocol))
        return self

    @model_validator(mode="after")
    def _validate_env(self) -> Manifest:
        # Three rules, each raising a single ValueError naming the offending value (the
        # `_validate_home_overlays` / `_validate_tool_names` style).
        #
        # NAME SHAPE extends D134's validate-at-parse principle to this sibling surface. D134
        # rejects "a secret key that is not a valid POSIX environment-variable name"; an `env`
        # name becomes an environment variable on the same container by the same mechanism, so
        # validating one and not the other would leave two siblings inconsistent — and an
        # ill-formed name would fail exactly the way D134 exists to prevent: a late k8s
        # API-server rejection of the pod spec instead of a crisp ManifestInvalid. This rule is
        # imposed on THIS surface independently: D134 is approved but unbuilt, so `secrets` has
        # no validator yet (slice 065 brings it into line on the same principle, and this does
        # not wait for it). `ManifestToolEnv` remains a third sibling with no name rule; aligning
        # it is outside this change's scope, noted so the asymmetry reads as known, not missed.
        #
        # A PLATFORM-OWNED name is refused rather than silently discarded — a dropped entry is
        # the drift class this surface exists to avoid.
        #
        # A DUPLICATE is refused rather than resolved last-one-wins, matching
        # `_validate_tool_names` / `_validate_port_names`.
        seen: set[str] = set()
        for entry in self.env:
            if not is_valid_env_var_name(entry.name):
                raise ValueError(
                    f"env name {entry.name!r} is not a valid POSIX environment-variable name "
                    "(a letter or '_', followed by letters, digits and '_')"
                )
            if is_platform_env_name(entry.name):
                raise ValueError(
                    f"env name {entry.name!r} is owned by the platform and cannot be declared in "
                    f"a manifest (the {PLATFORM_ENV_PREFIX!r} prefix is reserved by D106, and the "
                    "platform sets a fixed set of unprefixed names)"
                )
            if entry.name in seen:
                raise ValueError(f"duplicate env name {entry.name!r}")
            seen.add(entry.name)
        return self

    @model_validator(mode="after")
    def _validate_secrets(self) -> Manifest:
        # A secret key becomes an env-var name on the dev container (projected verbatim as a
        # secretKeyRef entry), so it must be a well-formed POSIX env-var name or the pod spec is
        # rejected late by the k8s API server instead of failing crisply at parse (D134). Shares the
        # `is_valid_env_var_name` predicate with `env` (and the controller's guard) — ONE name-shape
        # definition. UNLIKE `env`, a secret key is author-chosen and NOT platform-owned, so
        # `is_platform_env_name` is deliberately not applied here (per D134's wording).
        for key in self.secrets:
            if not is_valid_env_var_name(key):
                raise ValueError(
                    f"secret key {key!r} is not a valid POSIX environment-variable name "
                    "(a letter or '_', followed by letters, digits and '_')"
                )
        return self

    @model_validator(mode="after")
    def _validate_secret_files(self) -> Manifest:
        # A catalog key reaches the environment as a file or as one of its own `secrets` variables,
        # never both: a key named in both places is refused rather than resolved either way. A
        # duplicate is refused, like every other named list here.
        as_variables = set(self.secrets.values())
        seen: set[str] = set()
        for key in self.secret_files:
            if key in seen:
                raise ValueError(f"duplicate secretFiles key {key!r}")
            if key in as_variables:
                raise ValueError(
                    f"secretFiles key {key!r} is also a secrets value: a catalog key is delivered "
                    "as a file or as an environment variable, not both"
                )
            seen.add(key)
        return self
