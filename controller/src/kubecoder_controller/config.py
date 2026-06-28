"""Controller-owned configuration: the chart-delivered config file (profiles, service
catalog, secret catalog, namespace whitelist, env-pod placement, storage roots, images)
plus the operational settings the controller reads from its pod environment.

Two layers (slices/controller.md "Config model"):

- **Config file** (``KUBECODER_CONFIG``, a YAML ConfigMap the chart mounts) — the
  versioned, controller-owned definitions. Container specs (the dev ``mainContainer`` and
  each service ``container``) are kept as raw k8s YAML dicts; the controller composes them
  into the env pod (Phase 3b). Authoring keys are camelCase to match k8s (``mainContainer``,
  ``codeTunnel``, ``secretCatalog`` …).
- **Operational settings** (env vars) — the per-deployment, secret-backed bits: the
  surface ① API token, the controller's read-only GitHub token (R5), the ESO catalog
  Secret name, the event callback fan-out, and the node the controller (and every env pod)
  runs on (downward API ``spec.nodeName``).

**Startup guard (acceptance #3):** :func:`load_config` refuses to return a config whose
profile/service container YAML omits ``resources.limits.memory`` — the admission-gate
memory figure is sourced from that field (R7/D030), so a missing limit is a fatal config
error, not a silent default.
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from typing import Any

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator
from pydantic.alias_generators import to_camel

from kubecoder_contracts import GithubLevel, PortType

DEFAULT_CONFIG_PATH = "/etc/kubecoder/controller.yaml"

# Pool layout (D061): env folders sit at `<zfs>/<env-id>`; everything system-wide lives
# under `<zfs>/system/` (the shared home at `<zfs>/system/home`, the recents MRU). Keeping
# the pool root tidy means a stray `system/` dir is trivially distinguished from env folders.
SYSTEM_SUBDIR = "system"
HOME_SUBDIR = "home"


class ConfigError(Exception):
    """Raised when the controller config is missing/invalid — the controller must not
    start (so the bad config surfaces loudly at deploy rather than at first create)."""


class ConfigModel(BaseModel):
    """Base for config-file models: camelCase keys, snake_case fields, strict on input."""

    model_config = ConfigDict(
        alias_generator=to_camel,
        populate_by_name=True,
        extra="forbid",
    )


class NamespaceKind(StrEnum):
    user = "user"
    org = "org"


class WhitelistNamespace(ConfigModel):
    namespace: str
    kind: NamespaceKind  # selects /users/<u>/repos vs /orgs/<o>/repos (D047)


class CodeTunnelProfile(ConfigModel):
    auto_start: bool = True  # always-on by default (D057)


class ClaudeCodeProfile(ConfigModel):
    # Suppressed by default: an env does not auto-start a default `claude` session unless a
    # profile opts in (deployment-wide; never a per-manifest override).
    auto_start: bool = False


class ProfileConfig(ConfigModel):
    # Raw k8s container spec for the dev container (D030); the controller fills in
    # volumeMounts/env when it composes the pod. Memory limit is validated at startup.
    main_container: dict[str, Any]
    capabilities: list[str] = Field(default_factory=list)
    code_tunnel: CodeTunnelProfile = Field(default_factory=CodeTunnelProfile)
    claude_code: ClaudeCodeProfile = Field(default_factory=ClaudeCodeProfile)


class ServicePort(ConfigModel):
    port: int
    type: PortType = PortType.tcp


class ServiceConfig(ConfigModel):
    container: dict[str, Any]  # raw k8s sidecar spec (D029); memory limit validated
    subfolder: str
    # In-container path at which the env's ``<subfolder>`` is hostPath-mounted so the
    # service's data survives a pod restart/stop-start (R9 storage layout). Omitted ⇒ the
    # sidecar is ephemeral (its writes go to the container layer, lost on restart).
    data_path: str | None = None
    ports: list[ServicePort] = Field(default_factory=list)


class ToolchainConfig(ConfigModel):
    """An operator-curated catalog toolchain (D115), parallel to :class:`ServiceConfig`.

    Selected from a repo manifest's ``tools`` list by a ``{use: <name>}`` selector exactly as a
    service is. One raw k8s ``container`` spec (D029) carries the image / resources / env and the
    **explicit** keep-alive ``command``/``args`` — a toolchain never defaults ``command`` (unlike an
    inline ``ManifestTool``, which defaults to ``cat``), and the controller refuses to start if a
    toolchain omits its ``command`` or its ``resources.limits.memory`` (see
    :func:`assert_memory_limits`). The structured siblings mirror ``ServiceConfig`` minus the
    service-data fields: a toolchain has **no** ``subfolder``/``data_path`` (no service data
    folder).
    ``home_overlays`` are env-wide persistent overlays (unioned into the per-env persistent home
    tier); ``ports`` reuse :class:`ServicePort` for the rare toolchain that listens.
    """

    container: dict[str, Any]  # raw k8s sidecar spec (D029); memory limit + command validated
    home_overlays: list[str] = Field(default_factory=list)  # env-wide persistent overlays (D115)
    ports: list[ServicePort] = Field(default_factory=list)


class PlacementAffinity(ConfigModel):
    key: str
    value: str


class PlacementToleration(ConfigModel):
    key: str
    operator: str = "Equal"
    value: str | None = None
    effect: str = "NoSchedule"


class PlacementConfig(ConfigModel):
    # Env pods want the node that has the share AND is high-performance (D050); the keys
    # are config so repointing the labels repoints placement (no hardcoded node name).
    node_affinity: list[PlacementAffinity] = Field(default_factory=list)
    tolerations: list[PlacementToleration] = Field(default_factory=list)


class StorageConfig(ConfigModel):
    # Where the controller mounts the ZFS env-storage share (it owns the env folders +
    # each metadata.json there). Env folders live at `<zfs>/<env-id>`; everything
    # shared/system-wide lives under `<zfs>/system/` (the shared home, the recents MRU).
    zfs_mount_path: str = "/zfs"
    # The same dataset's path on the node — env pods hostPath-mount their subfolder from
    # here (env pods use hostPath subdirs, not a PVC — D050/R9).
    zfs_host_path: str
    # The single ZFS home shared by every env pod (D061): `<zfs>/system/home`, owned
    # `<home_uid>:<home_uid>`, mounted at `/home/<home_user>`. Holds the one shared
    # claude.ai credential + `~/.claude.json` (incl. the operator's MCP config), shell
    # history, dotfiles. User name + uid are configurable; default `ubuntu` / 1000.
    home_user: str = "ubuntu"
    home_uid: int = 1000

    @property
    def home_path(self) -> str:
        """The env-pod mount point for the shared home: ``/home/<home_user>``."""
        return f"/home/{self.home_user}"

    @property
    def home_host_path(self) -> str:
        """Node path of the shared home env pods hostPath-mount: ``<zfs-host>/system/home``."""
        return f"{self.zfs_host_path}/{SYSTEM_SUBDIR}/{HOME_SUBDIR}"

    @property
    def home_mount_path(self) -> str:
        """The shared home as the controller sees it on its mount: ``<zfs>/system/home``."""
        return f"{self.zfs_mount_path}/{SYSTEM_SUBDIR}/{HOME_SUBDIR}"


class GithubConfig(ConfigModel):
    api_base_url: str = "https://api.github.com"


class ImagesConfig(ConfigModel):
    # The worker ship image, mounted read-only as a k8s ImageVolume at /opt/kubecoder in each env
    # pod (D055/D121); the dev container launches the worker from /opt/kubecoder/bin/worker.
    worker: str
    # The local-home image whose root is `~/.local`'s contents; mounted as a k8s ImageVolume
    # at `$HOME/.local` so the kubelet distributes it instead of the home-seed init (D061).
    local_home: str


class DefaultManifestConfig(ConfigModel):
    # When a repo has no `.kubecoder/config.yaml`, the controller drops a default one in so
    # any whitelisted repo onboards without authoring a manifest first (no more 422 no-config).
    # `cwd` is always the repo's directory name; these knobs fill the rest.
    github: GithubLevel = GithubLevel.rw  # trust level for the auto-onboarded env
    profile: str | None = None  # else the controller's defaultProfile


class NodeConfig(ConfigModel):
    # The admission gate's hard cap: how many environments may run on this node. A count
    # cap (not memory) is the gate because the node is ballooned — its reported allocatable
    # memory is unreliable. Keyed by node name; the controller resolves which node an env
    # lands on from the node's placement labels (zpool topology, read from node metadata).
    max_environments: int


class KubeAccessConfig(ConfigModel):
    # The controller-global write-grant defaults (D085). An env's effective grant is the
    # manifest's tri-state per-cluster capability when set, else this default. Drives both
    # the elevated write-kubeconfig file projection and the worker present-flags.
    dev_write: bool = False  # authoring key devWrite
    prd_write: bool = False  # authoring key prdWrite


class ControllerConfig(ConfigModel):
    """The parsed controller config file."""

    default_profile: str
    # The external origin the operator's browser reaches the controller at (authoring key
    # externalBaseUrl), e.g. https://kubecoder.home. The surfaced tunnel `url` is an https link
    # under this origin that 307-redirects to the worker's raw vscode:// deep link (D089). The
    # chart delivers it at deploy (coupled config+chart, D085 shape); REQUIRED, no default, so a
    # missing key refuses startup rather than minting a broken link.
    external_base_url: str
    # The in-cluster origin the env pod's in-pod CLI reaches surface ① at (authoring key
    # internalBaseUrl), e.g. http://kubecoder-controller.<ns>.svc.cluster.local:<port>. Delivered
    # into each env pod as the plain ``KUBECODER_CONTROLLER_URL`` env var so a self-action token can
    # call the controller for its own env (slice 039, D102). The chart renders it at deploy (coupled
    # config+chart); REQUIRED, no default, and validated like external_base_url so a missing or
    # host-less value refuses startup rather than handing the pod a broken base URL.
    internal_base_url: str
    # The IANA timezone projected as the env pod's dev-container ``TZ`` (the dev image no longer
    # bakes one). Optional-with-default, so an absent key still parses. Deliberately un-validated:
    # a verbatim pass-through string — a bogus/empty value is projected as-is, never a startup
    # refusal (unlike external_base_url, which does validate).
    timezone: str = "Europe/Amsterdam"
    profiles: dict[str, ProfileConfig]
    services: dict[str, ServiceConfig] = Field(default_factory=dict)
    # The operator-curated toolchain catalog (D115), registered the same way as ``services``:
    # optional, default-empty, so an existing config without a ``toolchains`` block parses as-is.
    toolchains: dict[str, ToolchainConfig] = Field(default_factory=dict)
    secret_catalog: list[str] = Field(default_factory=list)  # catalog key names (ESO)
    whitelist: list[WhitelistNamespace] = Field(default_factory=list)
    placement: PlacementConfig = Field(default_factory=PlacementConfig)
    storage: StorageConfig
    github: GithubConfig = Field(default_factory=GithubConfig)
    images: ImagesConfig
    nodes: dict[str, NodeConfig] = Field(default_factory=dict)  # node-name -> admission cap
    default_manifest: DefaultManifestConfig = Field(default_factory=DefaultManifestConfig)
    # Global write-grant defaults (D085); the chart renders controllerConfig.kubeAccess so this
    # field is mandatory (extra=forbid would otherwise reject the delivered key).
    kube_access: KubeAccessConfig = Field(default_factory=KubeAccessConfig)

    @field_validator("external_base_url")
    @classmethod
    def _validate_external_base_url(cls, value: str) -> str:
        # Permissive on purpose (D5/D089): accept http or https, allow a port and a path, but
        # refuse an empty/scheme-less/host-less value so a malformed chart value (e.g.
        # "kubecoder.home") refuses startup rather than silently minting a broken, non-tappable
        # link. Do NOT mutate the value here — tunnel_open_url already rstrips at use.
        candidate = value.strip()
        for scheme in ("http://", "https://"):
            if candidate.startswith(scheme):
                host = candidate[len(scheme) :].split("/", 1)[0]
                if host:
                    return value
                break
        raise ValueError(
            "externalBaseUrl must be an http(s) origin with a host (e.g. https://kubecoder.home);"
            f" got {value!r}"
        )

    @field_validator("internal_base_url")
    @classmethod
    def _validate_internal_base_url(cls, value: str) -> str:
        # Same shape rule as external_base_url (D102): accept http or https with a host (a port and
        # a path are fine), but refuse an empty/scheme-less/host-less value so a malformed chart
        # value (e.g. "kubecoder-controller") refuses startup rather than handing the env pod a base
        # URL it cannot dial. Do NOT mutate the value here.
        candidate = value.strip()
        for scheme in ("http://", "https://"):
            if candidate.startswith(scheme):
                host = candidate[len(scheme) :].split("/", 1)[0]
                if host:
                    return value
                break
        raise ValueError(
            "internalBaseUrl must be an http(s) origin with a host"
            " (e.g. http://kubecoder-controller.kubecoder-prd.svc.cluster.local:8080);"
            f" got {value!r}"
        )

    def profile(self, name: str | None) -> ProfileConfig:
        """Resolve a profile by name, falling back to the default. Raises KeyError for an
        unknown explicit name (the manifest validator turns this into validation-error)."""
        key = name or self.default_profile
        return self.profiles[key]

    def whitelisted(self, namespace: str) -> WhitelistNamespace | None:
        for entry in self.whitelist:
            if entry.namespace == namespace:
                return entry
        return None

    def tunnel_open_url(self, env_id: str) -> str:
        """The single source-of-truth https link the controller surfaces for the tunnel (D089):
        ``<external_base_url>/environments/<env_id>/tunnel/open``. Trailing-slash-safe — the
        ``rstrip("/")`` guarantees no ``//`` before ``/environments/``. A pure string method (no
        imports) so both rewrite sites (``app.py`` route layer + ``store.py`` projection) reuse it
        without an import cycle. The link 307-redirects to the worker's raw vscode:// deep link."""
        base = self.external_base_url.rstrip("/")
        return f"{base}/environments/{env_id}/tunnel/open"


def container_memory_limit(container: Mapping[str, Any]) -> str | None:
    """The ``resources.limits.memory`` of a raw k8s container spec, or None if absent."""
    limits = (container.get("resources") or {}).get("limits") or {}
    value = limits.get("memory")
    return str(value) if value is not None else None


def profile_memory_limit(profile: ProfileConfig) -> str:
    """The dev container's memory limit — the SoT for admission (R7). Presence is
    guaranteed by the startup assertion, so this never returns None for a loaded config."""
    limit = container_memory_limit(profile.main_container)
    assert limit is not None  # enforced by assert_memory_limits at load
    return limit


def assert_memory_limits(config: ControllerConfig) -> None:
    """Startup guards: every profile/service/toolchain container YAML must set
    ``resources.limits.memory``, AND every toolchain container must declare an explicit
    ``command`` (toolchains never default ``command``, unlike inline tools — D115). A violation of
    either refuses startup with a single :class:`ConfigError`."""
    missing_memory: list[str] = []
    missing_command: list[str] = []
    for name, profile in config.profiles.items():
        if container_memory_limit(profile.main_container) is None:
            missing_memory.append(f"profile {name!r} mainContainer")
    for name, service in config.services.items():
        if container_memory_limit(service.container) is None:
            missing_memory.append(f"service {name!r} container")
    for name, toolchain in config.toolchains.items():
        if container_memory_limit(toolchain.container) is None:
            missing_memory.append(f"toolchain {name!r} container")
        if not toolchain.container.get("command"):  # absent, None, or empty list
            missing_command.append(f"toolchain {name!r} container")
    problems: list[str] = []
    if missing_memory:
        problems.append(
            "container memory limits are mandatory (resources.limits.memory); missing on: "
            + ", ".join(missing_memory)
        )
    if missing_command:
        problems.append(
            "toolchain containers must declare an explicit command (toolchains never default it, "
            "unlike inline tools); missing on: " + ", ".join(missing_command)
        )
    if problems:
        raise ConfigError("; ".join(problems))


def load_config(path: str | os.PathLike[str] | None = None) -> ControllerConfig:
    """Read + validate the controller config file, enforcing the memory-limit guard."""
    config_path = Path(path or os.environ.get("KUBECODER_CONFIG", DEFAULT_CONFIG_PATH))
    try:
        raw = yaml.safe_load(config_path.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise ConfigError(f"controller config not found at {config_path}") from exc
    except yaml.YAMLError as exc:
        raise ConfigError(f"controller config at {config_path} is not valid YAML: {exc}") from exc
    if not isinstance(raw, dict):
        raise ConfigError(f"controller config at {config_path} must be a YAML mapping")
    try:
        config = ControllerConfig.model_validate(raw)
    except ValidationError as exc:
        raise ConfigError(f"controller config at {config_path} is invalid:\n{exc}") from exc
    if config.default_profile not in config.profiles:
        raise ConfigError(
            f"defaultProfile {config.default_profile!r} is not defined in profiles"
        )
    assert_memory_limits(config)
    return config


@dataclass(frozen=True)
class Settings:
    """Operational settings from the pod environment (secret-backed where sensitive)."""

    config_path: Path
    namespace: str
    node_name: str | None  # downward API spec.nodeName — the placement node (admission)
    api_token: str | None  # surface ① bearer (the bot's token)
    github_token: str | None  # the controller's read-only GitHub token (R5)
    catalog_secret_name: str  # the ESO-materialised catalog Secret to secretKeyRef from
    callback_urls: list[str] = field(default_factory=list)  # event fan-out (3c)
    callback_secret: str | None = None


def _split_csv(value: str | None) -> list[str]:
    return [item.strip() for item in (value or "").split(",") if item.strip()]


def load_settings(environ: Mapping[str, str] | None = None) -> Settings:
    environ = os.environ if environ is None else environ
    return Settings(
        config_path=Path(environ.get("KUBECODER_CONFIG", DEFAULT_CONFIG_PATH)),
        namespace=environ.get("KUBECODER_NAMESPACE", "kubecoder-prd"),
        node_name=environ.get("KUBECODER_NODE_NAME"),
        api_token=environ.get("KUBECODER_API_TOKEN"),
        github_token=environ.get("KUBECODER_GITHUB_TOKEN"),
        catalog_secret_name=environ.get("KUBECODER_CATALOG_SECRET", "kubecoder-secret-catalog"),
        callback_urls=_split_csv(environ.get("KUBECODER_CALLBACK_URLS")),
        callback_secret=environ.get("KUBECODER_CALLBACK_SECRET"),
    )
