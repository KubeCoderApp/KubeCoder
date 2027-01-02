"""Controller-owned configuration: the chart-delivered config file (profiles, service and
toolchain catalogs, namespace whitelist, env-pod placement, storage roots, images) plus the
operational settings the controller reads from its pod environment.

Two layers (controller/docs/config/config-model.md):

- **Config file** (``KUBECODER_CONFIG``, a YAML ConfigMap the chart mounts) — the
  versioned, controller-owned definitions. Container specs (the dev ``mainContainer`` and
  each service ``container``) are kept as raw k8s YAML dicts; the controller composes them
  into the env pod (Phase 3b). Authoring keys are camelCase to match k8s (``mainContainer``,
  ``codeTunnel``, ``defaultProfile`` …).
- **Operational settings** (env vars) — the per-deployment, secret-backed bits: the
  surface ① client credentials (one ``KUBECODER_CLIENT_TOKEN_<NAME>`` per named client,
  :func:`_load_client_registry`), the controller's read-only GitHub token (R5), the catalog
  Secret name, the step-ca provisioner password the controller signs env SSH host keys
  with, the node the controller (and every env pod) runs on
  (downward API ``spec.nodeName``), and this controller's own deployment identity
  (downward API ``metadata.annotations['deployment']`` → ``KUBECODER_DEPLOYMENT_ID``; see
  :func:`_resolve_deployment_id`).

**Startup guard (acceptance #3):** :func:`load_config` refuses to return a config whose
profile/service container YAML omits ``resources.limits.memory`` — the admission-gate
memory figure is sourced from that field (R7/D030), so a missing limit is a fatal config
error, not a silent default. It likewise refuses a profile whose setup-wide ``env`` names a
platform-owned variable, repeats a name, or uses a non-POSIX name (D167; see
:func:`assert_profile_env_names`), a profile ``homeOverlays`` entry the composer could not realize
in an environment on that profile (see :func:`assert_profile_home_overlays`), and a service whose
``secrets`` declares a non-POSIX env-var name or one its own container ``env`` already carries, or
whose container ``env`` or ``secrets`` names a ``KUBECODER_`` variable — or whose container ``env``
holds a non-mapping entry (see :func:`assert_service_secret_env_names`), and a deployment-wide
``env`` or ``secrets`` name that is non-POSIX, platform-owned, a profile ``env`` name or declared by
both maps (see :func:`assert_deployment_env_names`). The SSH transport adds the last four: an
enabled ``sshd`` with no ``authorizedKeys``, and an ``sshd.stepCa`` block missing
``exposure.dnsSuffix``, ``KUBECODER_STEP_CA_PROVISIONER_PASSWORD`` or a ``KUBECODER_STEP_CA_ROOT``
naming a readable file (see :func:`assert_sshd_config`).
"""

from __future__ import annotations

import logging
import os
import re
import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import Any

import yaml
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    ValidationError,
    field_validator,
    model_validator,
)
from pydantic.alias_generators import to_camel

from kubecoder_contracts import (
    PLATFORM_ENV_PREFIX,
    GithubLevel,
    ManifestCapabilities,
    ManifestEnv,
    PortType,
    is_platform_env_name,
    is_valid_env_var_name,
    is_valid_home_overlay,
)

from .auth import ClientRegistry, normalize_client_name

logger = logging.getLogger(__name__)

DEFAULT_CONFIG_PATH = "/etc/kubecoder/controller.yaml"

# The prefix each named client's surface ① credential arrives under: ``KUBECODER_CLIENT_TOKEN_BOT``
# carries the ``bot`` client's credential. The registry is whatever such vars the pod environment
# actually carries, never a list the controller hard-codes — so adding a static client costs a chart
# entry and dropping one (a revocation) is an absent variable, not a startup failure.
CLIENT_TOKEN_ENV_PREFIX = "KUBECODER_CLIENT_TOKEN_"

# The controller's own deployment identity, handed in by the chart's Downward API from the
# controller pod's per-render `deployment` annotation (slice 083).
DEPLOYMENT_ID_ENV = "KUBECODER_DEPLOYMENT_ID"

# The step-ca provisioner password the controller feeds `step` when it signs an env's SSH host key
# (slice 170). From a Secret and deliberately NOT a config key: the config file is a plain
# ConfigMap.
STEP_CA_PROVISIONER_PASSWORD_ENV = "KUBECODER_STEP_CA_PROVISIONER_PASSWORD"

# The root certificate `step` is handed as `--root` when the controller signs an env's SSH host
# key. Deployment material, not a config key: the chart mounts the file into the controller pod
# and names it here, so rotating the CA is a chart change and no certificate is baked into the
# image. A configured ``sshd.stepCa`` requires it to name a readable file;
# :func:`assert_sshd_config` refuses startup otherwise.
STEP_CA_ROOT_ENV = "KUBECODER_STEP_CA_ROOT"

# The `fleetAdmin` capability's DEPLOYMENT half (slice 213): the in-cluster endpoint of KubeCoder's
# own north MCP adapter, and the NAME of the Secret holding the static bearer that adapter's north
# gate accepts. Both arrive as plain environment variables on the controller Deployment rather than
# as `controllerConfig` keys — `ControllerConfig` forbids extras, so a new key and its value have to
# land in one order (D191, `controller/docs/config/config-model.md`), whereas an env var an older
# image ignores is inert on every stage in either order. Either one absent or blank is a deployment
# that cannot provide the capability.
FLEET_ADAPTER_URL_ENV = "KUBECODER_MCP_URL"
FLEET_ADAPTER_SECRET_ENV = "KUBECODER_MCP_AUTH_SECRET"
# The key inside that Secret — the one the adapter's own Deployment reads. A constant on both sides
# of the repo boundary, not a third variable.
FLEET_ADAPTER_SECRET_KEY = "token"

# Pool layout (D061/D122): the pool root holds one per-project `<slug>/` dir (each nesting
# env-unique `envs/<hash>/` + env-shared `repos/<repo-slug>/`) plus `system/` (the shared home
# at `<zfs>/system/home`, the recents MRU). Keeping all system/shared state under `system/`
# means a `<slug>/` project dir is trivially distinguished from it.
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


class ProfileConfig(ConfigModel):
    # Raw k8s container spec for the dev container (D030); the controller fills in
    # volumeMounts/env when it composes the pod. Memory limit is validated at startup.
    main_container: dict[str, Any]
    # Setup-wide plain, non-secret env vars projected onto every env pod's dev container (D167),
    # merged with the repo manifest's own ``env`` (the manifest wins on a name declared at both
    # levels). A field OF THE PROFILE, a sibling of ``main_container`` and deliberately NOT a key
    # inside it: ``podcomposer._dev_container`` assigns ``container["env"]`` wholesale over the
    # copied ``main_container``, so anything authored under ``mainContainer.env`` is discarded.
    # The contracts env-pair model is reused rather than twinned, so both authoring levels are one
    # shape (and ``extra="forbid"`` there rejects ``valueFrom`` — plain values only). The three
    # name rules are enforced at startup by :func:`assert_profile_env_names`; the model itself
    # validates nothing beyond the pair's shape, exactly as ``ManifestEnv`` does at the other
    # level (its rules live on the parent ``Manifest``).
    env: list[ManifestEnv] = Field(default_factory=list)
    # Per-env persistent home overlays every environment on this profile gets (D096), unioned after
    # the controller's system list and ahead of the manifest's and the toolchains' by
    # ``podcomposer.persistent_overlay_dirs``. Held at startup by
    # :func:`assert_profile_home_overlays` to every rule a profile's list alone can break, since
    # an entry refused only at compose would refuse every environment on the profile — and, on the
    # default profile, the recovery pod those refusals fall back to.
    home_overlays: list[str] = Field(default_factory=list)


class ServicePort(ConfigModel):
    port: int
    type: PortType = PortType.tcp


class ServiceConfig(ConfigModel):
    container: dict[str, Any]  # raw k8s sidecar spec (D029); memory limit validated
    # In-container path at which the env's ``sidecars/<catalog key>`` dir is hostPath-mounted so
    # the service's data survives a pod restart/stop-start (R9 storage layout). Omitted ⇒ the
    # sidecar is ephemeral (its writes go to the container layer, lost on restart).
    data_path: str | None = None
    ports: list[ServicePort] = Field(default_factory=list)
    # Mount the env's ``/work`` read-write, each shared repo's overmount inside it, on the sidecar —
    # samba's ``/work``-only mount set (``podcomposer._service_sidecar``). No other tool-parity
    # mount or env var comes with it. A toolchain has no such key: it always mounts ``/work``.
    mount_work: bool = False
    # One-line operator-facing catalog blurb, served by ``GET /catalog`` / ``kc catalog`` (D183).
    # DISTINCT from ``instructions`` (D147) and NEVER projected into the env pod — it describes the
    # service in the catalog only. Empty ("") until the chart populates it.
    description: str = ""
    # Free-text guidance the controller projects into the env pod, where `kc env describe` surfaces
    # it so the agent knows what this service does (D147) — never the rendered CLAUDE.md. Sourced
    # from the SHARED catalog, so the same blurb renders in every env that uses this service. Static
    # text — no parameterization/templating (ports/commands are fixed). Empty ("") = no section
    # rendered; single word -> no alias.
    instructions: str = ""
    # ``{ENV_VAR: catalog-key}`` — catalog secrets this service needs, projected onto its sidecar as
    # ``secretKeyRef`` env vars against the controller's CONFIGURED catalog Secret (D031, never a
    # literal name), appended after the container's own ``env`` (``podcomposer._service_sidecar``).
    #
    # NOT gated on the environment's declared ``capabilities`` — a catalog service is operator-
    # curated, so an env selecting it receives whatever keys the entry names.
    #
    # A key the LIVE catalog does not hold refuses the whole environment, exactly as an unknown
    # service name does — see ``podcomposer.validate_catalog_names``. The env-var NAME is checked at
    # startup by :func:`assert_service_secret_env_names` — POSIX shape, no ``KUBECODER_`` name, and
    # no collision with a name the container's own ``env`` declares; the catalog key deliberately
    # carries no shape rule, and is deliberately NOT checked at startup: the catalog is live and the
    # config load is not, so an operator's key removal must not become a controller that will not
    # boot.
    secrets: dict[str, str] = Field(default_factory=dict)


# Kubernetes quantity for a toolchain sidecar's ``/dev/shm`` ``emptyDir`` sizeLimit (D117):
# a positive number (int or decimal) optionally suffixed binary-SI (Ki/Mi/Gi/Ti) or decimal-SI
# (k/M/G/T) — e.g. ``512Mi``, ``1Gi``, ``1.5Gi``, ``2G``, ``134217728``. Duplicated VERBATIM from
# the committed ``kubecoder_contracts.manifest._SHM_QUANTITY`` (which validates the inline
# ``ManifestTool`` copies) rather than imported — that name is private and this keeps the controller
# config self-contained; keep the two in lockstep. The ``> 0`` positivity is enforced separately
# (this pattern alone still matches ``0``/``0.0``).
_SHM_QUANTITY = re.compile(r"^(?P<value>\d+(?:\.\d+)?)(Ki|Mi|Gi|Ti|k|M|G|T)?$")


class ToolchainConfig(ConfigModel):
    """An operator-curated catalog toolchain (D115), parallel to :class:`ServiceConfig`.

    Selected from a repo manifest's ``tools`` list by a ``{use: <name>}`` selector exactly as a
    service is. One raw k8s ``container`` spec (D029) carries the image / resources / env, but NOT
    ``command``/``args``: the composer authors every tool sidecar's command (the exec daemon, slice
    125), so a declared one is refused at startup — as is a missing ``resources.limits.memory``
    (see :func:`assert_memory_limits`). The structured siblings mirror ``ServiceConfig`` minus the
    service-data field: a toolchain has **no** ``data_path`` (no service data folder).
    ``home_overlays`` are env-wide persistent overlays (unioned into the per-env persistent home
    tier); ``ports`` reuse :class:`ServicePort` for the rare toolchain that listens.

    ``activation_wrapper`` + ``shm_size`` mirror the committed :class:`~kubecoder_contracts.\
manifest.ManifestTool` fields exactly (D117), so a curated toolchain gains the same tool-container
    parity knobs an inline tool has: an ``argv`` exec-prefix the worker's ``cexec`` prepends to a
    remote command, and a ``/dev/shm`` ``emptyDir`` sizeLimit. Both default absent (``None``);
    ``ConfigModel`` auto-aliases them to ``activationWrapper`` / ``shmSize``.

    ``skip_parity_checks`` is an operator-curated **run property**, delivered to the worker's
    ``cexec`` on the off-wire tool-activation channel (podcomposer ``_tool_activation_map``):
    whether ``cexec`` suppresses its advisory passwd/HOME parity warnings for a toolchain image
    whose passwd database we do not control.
    """

    container: dict[str, Any]  # raw k8s sidecar spec (D029); memory limit + no command/args
    # One-line operator-facing catalog blurb, served by ``GET /catalog`` / ``kc catalog`` (D183).
    # DISTINCT from ``instructions`` (D147) and NEVER projected into the env pod. Empty ("") until
    # the chart populates it.
    description: str = ""
    # Free-text guidance the controller projects into the env pod, where `kc env describe` surfaces
    # it so the agent knows what this toolchain does (D147) — never the rendered CLAUDE.md. Sourced
    # from the SHARED catalog (like ``ServiceConfig``, unlike an inline ``ManifestTool`` which
    # carries its own), so the same blurb renders in every env that selects this toolchain. Static
    # text — no parameterization. Empty ("") = no section rendered.
    instructions: str = ""
    home_overlays: list[str] = Field(default_factory=list)  # env-wide persistent overlays (D115)
    ports: list[ServicePort] = Field(default_factory=list)
    # An argv exec-prefix the worker's ``cexec`` prepends to this toolchain's remote command (D117):
    # ``argv[0]`` is an executable path IN THE TOOLCHAIN IMAGE and is NOT sourced. Absent (None)
    # means "no wrapper". Mirrors ``ManifestTool.activation_wrapper``.
    activation_wrapper: list[str] | None = None
    # A Kubernetes quantity string used as the ``emptyDir`` ``sizeLimit`` for the toolchain
    # sidecar's ``/dev/shm`` (Chromium/Playwright outgrow the 64 MB default). Absent (None) is the
    # default (no oversized mount). Mirrors ``ManifestTool.shm_size``.
    shm_size: str | None = None
    # When true, ``cexec`` omits its advisory passwd/HOME parity warnings for this toolchain — a
    # toolchain image we do not control may carry no ``getent``/passwd entry, so the warning is a
    # false alarm. Default off; delivered onward on the tool-activation channel.
    skip_parity_checks: bool = False

    @model_validator(mode="after")
    def _validate_toolchain(self) -> ToolchainConfig:
        # Mirror ``kubecoder_contracts.manifest.ManifestTool._validate_tool`` EXACTLY for the two
        # optional fields (contracts validates the inline-tool copies; this validates the catalog
        # copies). A violation raises ``ValueError`` -> ``ValidationError`` -> (via ``load_config``)
        # ``ConfigError`` -> startup refusal, the fail-loud posture of ``assert_memory_limits``.
        if self.shm_size is not None:
            # A present ``/dev/shm`` size must be a well-formed, positive Kubernetes quantity so a
            # bad value fails at startup rather than at pod admission (as with limits.memory).
            match = _SHM_QUANTITY.fullmatch(self.shm_size)
            if match is None or float(match.group("value")) <= 0:
                raise ValueError(
                    f"toolchain shmSize {self.shm_size!r} is not a positive Kubernetes quantity "
                    "(a number optionally suffixed Ki/Mi/Gi/Ti or k/M/G/T, e.g. '512Mi')"
                )
        if self.activation_wrapper is not None:
            # A set-but-empty wrapper is a config error, not a synonym for absent (= None): reject
            # an empty list and a blank/whitespace-only argv[0]. argv[0] is an executable in the
            # target image; the "exists / is executable" check is the worker's runtime preflight.
            if not self.activation_wrapper or not self.activation_wrapper[0].strip():
                raise ValueError(
                    "toolchain activationWrapper must be a non-empty argv whose first element "
                    "(the executable path in the toolchain image) is not blank"
                )
        # The parity composer (``podcomposer._tool_sidecar_env``) merges the controller's
        # authoritative env block onto the toolchain sidecar by ITERATING the raw
        # ``container.env`` and reading ``entry['name']`` per item (D117). Guard the exact shape
        # it relies on — a list of mappings each carrying a non-empty string ``name`` — so a
        # malformed catalog env fails loud at startup (ValidationError -> ConfigError, like
        # assert_memory_limits) instead of crashing pod composition with an opaque AttributeError.
        # Values / valueFrom are k8s' concern; this does NOT over-validate other raw-container
        # fields.
        env = self.container.get("env")
        if env is not None:
            if not isinstance(env, list):
                raise ValueError(
                    "toolchain container.env must be a list of {name, ...} env entries, "
                    f"got {type(env).__name__}"
                )
            for item in env:
                name = item.get("name") if isinstance(item, Mapping) else None
                if not isinstance(name, str) or not name:
                    raise ValueError(
                        f"toolchain container.env entry {item!r} must be a mapping carrying a "
                        "non-empty string 'name'"
                    )
        return self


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
    # are config so repointing the labels repoints placement (no hardcoded node name). Empty means
    # the node the controller runs on (``Settings.node_name``), which then needs no label.
    node_affinity: list[PlacementAffinity] = Field(default_factory=list)
    tolerations: list[PlacementToleration] = Field(default_factory=list)


# A DNS-1123 *label*: lowercase alphanumerics and ``-``, starting and ending alphanumeric. The
# pattern is unbounded, so every caller pairs it with its own ``len <= 63``. ``podcomposer`` uses it
# for the Kubernetes object and volume names it derives.
DNS1123_LABEL = re.compile(r"[a-z0-9]([-a-z0-9]*[a-z0-9])?")

# A dotted DNS name in lowercase RFC 1123 labels, carrying no leading or trailing dot — the alphabet
# and dot placement, nothing else. RFC 1123's length bounds are no part of a character class, so
# :func:`_dns_subdomain_problem` applies them beside it. Together they bound what a deployment
# authors as ``exposure.dnsSuffix``; the ``<env-id>.<suffix>`` a naming site joins is longer than
# either and is not bounded here (``naming.offload_host``).
_DNS_SUFFIX = re.compile(r"[a-z0-9]([-a-z0-9]*[a-z0-9])?(\.[a-z0-9]([-a-z0-9]*[a-z0-9])?)*")

# The name half of a Kubernetes qualified name — an annotation key's part after the optional
# ``<dns-subdomain>/`` prefix: alphanumerics, ``-``, ``_`` and ``.``, starting and ending
# alphanumeric. Unbounded like the label above; the ≤63 bound is applied beside it.
_QUALIFIED_NAME = re.compile(r"[A-Za-z0-9]([-A-Za-z0-9_.]*[A-Za-z0-9])?")


def _dns_subdomain_problem(value: str) -> str | None:
    """``None`` if ``value`` is an RFC 1123 DNS subdomain, else the phrase naming what is wrong."""
    if not _DNS_SUFFIX.fullmatch(value):
        return "must be a lowercase dotted DNS name with no leading or trailing dot"
    if len(value) > 253:
        return f"is {len(value)} characters, over the 253-character limit on a DNS name"
    for label in value.split("."):
        if len(label) > 63:
            return (
                f"has a {len(label)}-character label {label!r}, over the 63-character limit on a "
                "DNS label"
            )
    return None


def _annotation_key_problem(key: str) -> str | None:
    """``None`` if ``key`` is a Kubernetes qualified name — what the API server requires of an
    annotation key — else the phrase naming what is wrong."""
    prefix, slash, name = key.rpartition("/")
    if slash:
        problem = _dns_subdomain_problem(prefix)
        if problem is not None:
            return f"has a prefix that {problem}"
    if not name or len(name) > 63:
        return f"has a {len(name)}-character name part, outside the 1..63 a qualified name allows"
    if not _QUALIFIED_NAME.fullmatch(name):
        return (
            "has a name part that is not alphanumerics, '-', '_' and '.' starting and ending "
            "alphanumeric"
        )
    return None


# The placeholders an exposure annotation template may name, substituted at compose time
# (``podcomposer``): ``{host}`` is the Service's own DNS name, which there is only under a
# ``dnsSuffix``, ``{port}`` the offloaded port number, which only a front Service has. Each map's
# templates are trial-rendered against its own set at load, so any template that cannot render — an
# unknown placeholder, a replacement field nested in a format spec, an unbalanced brace — fails the
# deploy instead of every pod composition.
_SERVICE_ANNOTATION_PLACEHOLDERS = frozenset({"host"})
_FRONT_SERVICE_ANNOTATION_PLACEHOLDERS = frozenset({"host", "port"})

# The stand-in every placeholder is bound to for the load-time trial render. Non-empty and
# alphabetic, matching the strings ``_render_annotations`` actually substitutes (a port arrives as
# ``str(p.port)``), so a template that renders here renders at compose time.
_ANNOTATION_RENDER_SENTINEL = "x"


def _validate_annotation_templates(
    templates: dict[str, str], key: str, placeholders: frozenset[str]
) -> dict[str, str]:
    available = ", ".join(f"{{{p}}}" for p in sorted(placeholders)) or "(none)"
    for name, template in templates.items():
        problem = _annotation_key_problem(name)
        if problem is not None:
            raise ValueError(
                f"exposure.{key} key {name!r} {problem}; a Kubernetes annotation key is an "
                "optional DNS-subdomain prefix and a '/', then a name of alphanumerics, '-', '_' "
                "and '.'"
            )
        # Rendered, not parsed: ``Formatter().parse`` reports a replacement field nested in a
        # format spec as part of the spec, so ``{host:{port}}`` reads as naming ``host`` alone and
        # then raises at compose time. A trial render is what the composer does.
        try:
            template.format(**dict.fromkeys(placeholders, _ANNOTATION_RENDER_SENTINEL))
        except (LookupError, ValueError, TypeError, AttributeError) as exc:
            raise ValueError(
                f"exposure.{key} template for {name!r} does not render: {template!r} "
                f"({type(exc).__name__}: {exc}); available placeholder(s): {available}"
            ) from exc
    return templates


def _names_host(template: str) -> bool:
    """Whether ``template`` names ``{host}``, read off a render without it."""
    try:
        template.format(port=_ANNOTATION_RENDER_SENTINEL)
    except KeyError:
        return True
    return False


class ExposureConfig(ConfigModel):
    # The DNS suffix every naming site joins the env-id onto: the env Service's DNS name
    # ``<env-id>.<suffix>``, an offloaded port's edge host ``<port-name>.<env-id>.<suffix>``, the
    # read model's ``dnsName`` and the SSH host certificate's key-id and principals. Authored
    # without the joining dot — ``naming`` supplies it. Empty ⇒ no env has a DNS name, and each is
    # reached at the IPv4 address its load balancer gave it (``env_shape.reached_at``).
    dns_suffix: str = ""

    # The annotations the controller stamps on the env LoadBalancer Service, and on each
    # ``sslOffload`` front Service, as ``annotation-key: value-template``. The exposure provider's
    # vocabulary is the deployment's: an external-dns key set, or none at all, costs config rather
    # than code. Default-empty: a deployment that names none stamps none. A front map that holds
    # anything is also what says an HTTPS proxy reads it, so an offloaded port's URL is its edge
    # host's only then (``env_shape``).
    service_annotations: dict[str, str] = Field(default_factory=dict)
    front_service_annotations: dict[str, str] = Field(default_factory=dict)

    @field_validator("dns_suffix")
    @classmethod
    def _validate_dns_suffix(cls, value: str) -> str:
        if not value:
            return value
        # Validated like external_base_url rather than passed through like timezone: the suffix
        # reaches SSH host-certificate principals and edge hostnames, so a value carrying the
        # joining dot itself (".example.com"), one that is no DNS name at all, or one past RFC
        # 1123's length bounds mints names that fail at TLS/SSH time on a cluster rather than at
        # deploy.
        problem = _dns_subdomain_problem(value)
        if problem is not None:
            raise ValueError(f"exposure.dnsSuffix {problem} (e.g. envs.example.com); got {value!r}")
        return value

    @field_validator("service_annotations")
    @classmethod
    def _validate_service_annotations(cls, value: dict[str, str]) -> dict[str, str]:
        return _validate_annotation_templates(
            value, "serviceAnnotations", _SERVICE_ANNOTATION_PLACEHOLDERS
        )

    @field_validator("front_service_annotations")
    @classmethod
    def _validate_front_service_annotations(cls, value: dict[str, str]) -> dict[str, str]:
        return _validate_annotation_templates(
            value, "frontServiceAnnotations", _FRONT_SERVICE_ANNOTATION_PLACEHOLDERS
        )

    @model_validator(mode="after")
    def _validate_host_has_a_name(self) -> ExposureConfig:
        # ``{host}`` is a DNS name, so a template that names it has nothing to render without a
        # suffix. An address is no stand-in: what reads the annotation publishes or routes a name.
        if self.dns_suffix:
            return self
        for key, templates in (
            ("serviceAnnotations", self.service_annotations),
            ("frontServiceAnnotations", self.front_service_annotations),
        ):
            for name, template in templates.items():
                if _names_host(template):
                    raise ValueError(
                        f"exposure.{key} template for {name!r} names {{host}}, the DNS name that "
                        f"only exposure.dnsSuffix gives an environment: {template!r}; set "
                        "exposure.dnsSuffix, or take the annotation out"
                    )
        return self


class StorageConfig(ConfigModel):
    # Where the controller mounts the ZFS env-storage share (it owns the env folders +
    # each metadata.json there). Env folders live at `<zfs>/<slug>/envs/<hash>` and shared
    # clones at `<zfs>/<slug>/repos/<repo-slug>` (D122); everything shared/system-wide lives
    # under `<zfs>/system/` (the shared home, the recents MRU).
    zfs_mount_path: str = "/zfs"
    # The same dataset's path on the node — env pods hostPath-mount their subfolder (under
    # `<zfs-host>/<slug>/envs/<hash>`) from here (env pods use hostPath subdirs, not a PVC —
    # D050/R9).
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
    # The one host the controller builds a clone URL on, accepts a shared extra repo on, and embeds
    # its PAT for (D135) — a bare host name, so a GitHub Enterprise deployment retargets the clone
    # as ``api_base_url`` already retargets enumeration. Deliberately NOT derived from
    # ``api_base_url``: the credential's destination is declared, never inferred from a
    # differently-purposed setting.
    clone_host: str = "github.com"

    @field_validator("clone_host")
    @classmethod
    def _validate_clone_host(cls, value: str) -> str:
        # Every reader concatenates this into ``https://<host>/``, so a scheme or a path in the
        # value builds a prefix no url can match: the clone would run token-less and every shared
        # repo url would be refused. Refused at load, where the deployment's declaration is at
        # fault.
        if value.split() != [value] or "/" in value:
            raise ValueError(
                f"cloneHost {value!r} must be a bare host name (no scheme, no path, no spaces)"
            )
        return value


class ImagesConfig(ConfigModel):
    # The worker ship image, whose root IS the binaries directory; mounted read-only as a k8s
    # ImageVolume at /opt/kubecoder/bin in each env pod (D055/D121), which is where the dev
    # container's args[0] and every tool sidecar's exec-daemon command resolve.
    worker: str
    # The vsix ship image, whose root carries the packaged VS Code extension (``extension.vsix``)
    # and nothing else; mounted read-only at /opt/kubecoder/share on the DEV container only — the
    # sibling directory the worker resolves off its own executable (D095). A separate image from
    # ``worker`` so the extension stops riding into tool sidecars that never use it.
    vsix: str
    # The local-home image whose root is `~/.local`'s contents; mounted as a k8s ImageVolume
    # at `$HOME/.local` so the kubelet distributes it instead of the home-seed init (D061).
    local_home: str


class DigestRegistryConfig(ConfigModel):
    """A registry whose environment-facility images a bring-up composes by digest (D274). The
    controller asks it for a tag's manifest digest anonymously; a registry that wants credentials
    answers 401, and its references take the fallback."""

    # The reference prefix up to the first ``/`` — ``registry.example:5000`` in
    # ``registry.example:5000/dev:latest`` — compared verbatim.
    host: str
    # Authoring key plainHttp: the lookup goes to ``http://`` rather than ``https://``.
    plain_http: bool = False

    @field_validator("host")
    @classmethod
    def _validate_host(cls, value: str) -> str:
        # A reference's registry part never carries a scheme, a path or a space, so a host that
        # does matches no reference and resolves nothing, silently.
        if value.split() != [value] or "/" in value:
            raise ValueError(
                f"digest registry host {value!r} must be a bare host[:port] (no scheme, no path, "
                "no spaces)"
            )
        return value


class SambaConfig(ConfigModel):
    """The Samba ``/work`` sidecar (D139) — optional env-pod infrastructure the controller composes
    into every env pod when this block is present (its presence is the deployment-wide on/off
    switch). The chart delivers all four values: the image (an app pin like the worker's, composed
    as written), the ConfigMap (``smb.conf`` + the make-users init script), the dedicated single-key
    credential Secret, and the limits-only ``resources``. The controller only references the
    ConfigMap/Secret by name and passes ``resources`` through verbatim (like
    ``ServiceConfig``/``ToolchainConfig`` raw specs). The ``limits.memory`` presence is enforced at
    startup by :func:`assert_memory_limits`."""

    image: str
    config_map: str  # authoring key configMap — chart ConfigMap: smb.conf + 00-make-users.sh
    credential_secret: str  # authoring key credentialSecret — the dedicated samba-only Secret
    # Raw k8s resources dict (D029/D030 convention); limits-only — the composer books the memory
    # request at 0 when it composes the sidecar (D124), so the chart declares no requests. Otherwise
    # passed to the sidecar verbatim; the startup guard enforces ``resources.limits.memory``
    # presence.
    resources: dict[str, Any]


class ImageBuilderConfig(ConfigModel):
    """The image-builder (kaniko) sidecar — optional env-pod infrastructure the controller composes
    into an env pod when this block is present AND the environment's manifest opts in. Unlike
    :class:`SambaConfig`, whose presence is the whole switch, this block is only the **deployment**
    half: it says the deployment *can* build. The manifest's ``imageBuilder`` key says this
    environment *does*. Either half alone composes no builder.

    The chart delivers all three values. ``executor_flags`` is the trailing argv the composer hands
    the daemon's own command line (``--insecure``, ``--cleanup``, … ): it lives here rather than in
    the worker precisely so changing a flag is a chart change, never a worker release. The
    ``limits.memory`` presence is enforced at startup by :func:`assert_memory_limits`."""

    # The builder image ref — the stock upstream kaniko reference in the shipped chart.
    image: str
    # Raw k8s resources dict (D029/D030 convention); limits-only — the composer books the memory
    # request at 0 when it composes the sidecar (D124), so the chart declares no requests.
    resources: dict[str, Any]
    # The executor flags the daemon prepends to every build's argv, authoring key executorFlags.
    # REQUIRED rather than default-empty: the list carries the deployment's registry policy (e.g.
    # ``--insecure-registry=registry.example.com:5000``), so a chart that forgot the key must refuse
    # startup rather than compose a builder that silently cannot reach the registry.
    executor_flags: list[str]


class DefaultManifestConfig(ConfigModel):
    # When a repo has no `.kubecoder/config.yaml`, the controller drops a default one in so
    # any whitelisted repo onboards without authoring a manifest first (a missing manifest is
    # never an error). `cwd` is always the repo's directory name; these knobs fill the rest.
    github: GithubLevel = GithubLevel.rw  # trust level for the auto-onboarded env
    profile: str | None = None  # else the controller's defaultProfile


class NodeConfig(ConfigModel):
    # The admission gate's hard cap: how many environments may run on this node. A count cap (not
    # memory) is the gate by policy (D066) — env pods book a 0 memory request (D124), so the
    # scheduler does not bound them and this count is the only capacity governor. Keyed by node
    # name; which node an env lands on is ``CapacityService.target_node``'s answer.
    max_environments: int


class StepCaConfig(ConfigModel):
    """The step-ca the controller signs each env's SSH host key against (authoring key
    ``stepCa``). Absent ⇒ every env's sshd runs on one shared bare host key and clients TOFU once
    per address.

    Carries no root PEM: ``step`` has no system-trust fallback and takes the root as an explicit
    ``--root`` flag, and the file it names is deployment material the pod is handed by path
    (:data:`STEP_CA_ROOT_ENV`). The provisioner PASSWORD is not config either — it arrives as
    :data:`STEP_CA_PROVISIONER_PASSWORD_ENV` off the pod environment. Both are deployment inputs to
    the same signing call, and :func:`assert_sshd_config` refuses startup when this block is present
    without either of them."""

    ca_url: str  # authoring key caUrl, e.g. https://ca.example.com
    # The JWK provisioner. It is used for SSH HOST certificates only and never for an X.509 leaf —
    # the deployed step-ca loads no per-provisioner policy from its file-based ca.json, so that
    # scope is a property of the controller's own calls, not something the CA refuses.
    provisioner: str


class SshdConfig(ConfigModel):
    """The in-pod SSH transport (slice 170) — deployment-wide only, no per-env override and no
    start/stop: when ``enabled``, every env pod composes it. ``authorizedKeys`` is read once at env
    start, so a change takes effect on the next roll like every other ``controllerConfig`` change;
    there is no live-reload machinery.

    Unlike :class:`SambaConfig`, presence is NOT the switch — ``enabled`` is, and an absent block is
    exactly ``enabled: false`` (hence the default_factory on :attr:`ControllerConfig.sshd` rather
    than an optional). That is also the safe resting value prd genuinely runs on between the
    promotion and its own values overlay (D191)."""

    enabled: bool = False
    # OpenSSH public-key lines, passed to the worker verbatim. Default-empty so an absent block
    # parses; :func:`assert_sshd_config` refuses an ENABLED sshd whose list is empty, which would
    # otherwise compose a listener nobody can authenticate to.
    authorized_keys: list[str] = Field(default_factory=list)
    step_ca: StepCaConfig | None = None


class CodeTunnelConfig(ConfigModel):
    """The VS Code tunnel (slice 171) — deployment-wide only, the single place the tunnel is
    configured: neither a repo manifest nor a profile can ask for one.

    Shaped like :class:`SshdConfig` rather than :class:`SambaConfig`: ``enabled`` is the switch,
    not the block's presence, so an absent block is exactly ``enabled: false`` (hence the
    default_factory on :attr:`ControllerConfig.code_tunnel` rather than an optional)."""

    enabled: bool = False
    # Meaningful only under an enabled tunnel: true ⇒ the tunnel starts with the pod, false ⇒ the
    # on-demand "Start tunnel" flow.
    auto_start: bool = False


class TimersConfig(ConfigModel):
    """The deployment's timers (slice 227) — scheduled prompts the controller runs as headless
    sessions. An absent block is every default."""

    # How long one run's turn may take, from its prompt being sent to its result, before the run
    # interrupts it and records ``failed / timeout``. One value for every timer.
    run_timeout_minutes: int = Field(default=60, gt=0)
    # How many environments a scheduled run may start above a node's ``maxEnvironments`` (one value
    # for every node). 0 admits none.
    overflow_slots: int = Field(default=0, ge=0)
    # How long a scheduled run that finds no slot, normal or overflow, waits for one before it is
    # skipped ``no-capacity``. 0 waits not at all.
    queue_minutes: int = Field(default=0, ge=0)


# The grant names ``kubeconfigs`` may not use: the fields ``ManifestCapabilities`` declares itself,
# which its ``extra="allow"`` free-form grant keys can therefore never carry — under either
# authoring key, since ``ManifestBase`` sets ``populate_by_name`` and ``fleet_admin`` populates the
# built-in exactly as ``fleetAdmin`` does. Derived from the model so a field added there tomorrow is
# reserved here with no edit.
_RESERVED_GRANT_NAMES = frozenset(
    key
    for name, field in ManifestCapabilities.model_fields.items()
    for key in (name, field.alias)
    if key
)


class KubeconfigGrantConfig(ConfigModel):
    """The grant an env's manifest opts in or out of for one kubeconfig file (D085).

    ``name`` is the ``capabilities.<name>`` key an env's ``.kubecoder/config.yaml`` writes, and
    ``default`` is what an env that says nothing gets. The controller refuses a manifest naming a
    grant no entry declares, so this list is also the admissible capability-name set."""

    name: str
    default: bool = False


class KubeconfigConfig(ConfigModel):
    """One kubeconfig file the DEPLOYMENT declares (D085): which catalog key holds it, what it
    lands as under ``~/.kube``, who gets it, and what it grants.

    The controller names no kubeconfig file and knows no cluster of its own (D217): this list is
    the whole of what it projects, what it requires of the catalog, and what it tells the worker
    to describe in an env's CLAUDE.md."""

    file: str  # authoring key file — the bare file name under ~/.kube (e.g. ``config``)
    catalog_key: str  # authoring key catalogKey — the catalog Secret's key holding the file
    # Rendered verbatim into the env's CLAUDE.md, so it is the deployment's own words about what
    # this file grants — the only place cluster-specific prose lives.
    description: str
    # Absent ⇒ every env gets the file. Present ⇒ the file is projected only for an env whose
    # effective grant is true.
    grant: KubeconfigGrantConfig | None = None


class ControllerConfig(ConfigModel):
    """The parsed controller config file."""

    default_profile: str
    # The external origin the operator's browser reaches the controller at (authoring key
    # externalBaseUrl), e.g. https://kubecoder.example.com. The surfaced tunnel `url` is an https
    # link under this origin that 307-redirects to the worker's raw vscode:// deep link (D089). The
    # chart delivers it at deploy (coupled config+chart, D085 shape); REQUIRED, no default, so a
    # missing key refuses startup rather than minting a broken link.
    external_base_url: str
    # The in-cluster origin the env pod's in-pod clients — the worker's ``kc`` CLI, the VS Code
    # extension — reach surface ① at (authoring key internalBaseUrl), e.g.
    # http://kubecoder-controller.<ns>.svc.cluster.local:<port>. Delivered into each env pod as the
    # plain ``KUBECODER_CONTROLLER_URL`` env var so a self-action token can call the controller for
    # its own env (slice 039, D102). The chart renders it at deploy (coupled config+chart);
    # REQUIRED, no default, and validated like external_base_url so a missing or host-less value
    # refuses startup rather than handing the pod a broken base URL.
    internal_base_url: str
    # The opaque Headlamp container-logs deep-link template the short ``GET /logs/{envId}`` redirect
    # resolves (authoring key headlampLogsUrl), carrying a literal ``{env_id}`` token the controller
    # substitutes with the env id (D171). OPTIONAL, default unset — this is forced, not a
    # preference: the config is ``extra=forbid`` and chart-delivered, so a REQUIRED key would refuse
    # startup until the chart lands, and that chart change is an operator-gated deployment tail.
    # Unset ⇒ the route 404s. Deliberately un-validated, like ``timezone``: an operator-owned
    # verbatim pass-through (a template carrying no ``{env_id}`` token redirects to itself), never
    # a startup refusal — unlike external_base_url, which does validate.
    headlamp_logs_url: str | None = None
    # The IANA timezone projected as the env pod's dev-container ``TZ`` (the dev image no longer
    # bakes one). Optional-with-default, so an absent key still parses. Deliberately un-validated:
    # a verbatim pass-through string — a bogus/empty value is projected as-is, never a startup
    # refusal (unlike external_base_url, which does validate).
    timezone: str = "Europe/Amsterdam"
    # The number of tunnel reservations KubeCoder may hold at once (slice 105, R1), counted over
    # the ledger of persisted per-env ``code_tunnel.json`` files (tunnel_reservations.py). A budget
    # for what KUBECODER allocates — the operator may use the account's remaining slots for other
    # purposes — never a claim about the account's true total. Optional-with-default (the
    # ``timezone`` form), so an absent key still parses; the reaper's 10-minute reclaim delay is
    # deliberately a module constant, not a sibling key here (design §10a).
    max_tunnels: int = 10
    profiles: dict[str, ProfileConfig]
    services: dict[str, ServiceConfig] = Field(default_factory=dict)
    # The operator-curated toolchain catalog (D115), registered the same way as ``services``:
    # optional, default-empty, so an existing config without a ``toolchains`` block parses as-is.
    toolchains: dict[str, ToolchainConfig] = Field(default_factory=dict)
    whitelist: list[WhitelistNamespace] = Field(default_factory=list)
    placement: PlacementConfig = Field(default_factory=PlacementConfig)
    # How an env is reachable from outside the cluster. Default-empty: a deployment without DNS of
    # its own needs none of it, and its envs are reached at their IP addresses.
    exposure: ExposureConfig = Field(default_factory=ExposureConfig)
    storage: StorageConfig
    github: GithubConfig = Field(default_factory=GithubConfig)
    images: ImagesConfig
    # The registries a bring-up resolves facility images on (D274). Default-empty (D191): a stage
    # without the key resolves nothing and composes every reference as written.
    digest_registries: list[DigestRegistryConfig] = Field(default_factory=list)
    # The optional Samba /work sidecar (D139): present ⇒ every env pod gets the samba native
    # sidecar + a 445/TCP Service port; absent (default None) ⇒ no samba anywhere and composition
    # is byte-for-byte unchanged. The presence is the deployment-wide on/off switch.
    samba: SambaConfig | None = None
    # The name of a node-loaded AppArmor profile (slice 249) the composer stamps as a ``Localhost``
    # ``appArmorProfile`` on every env pod's dev container and tool sidecars — the containers a
    # sandboxed headless session's box is built in. Optional-with-default (D191): the key ships one
    # release ahead of the stage values that set it, and unset is the safe resting value — nothing
    # is stamped and the worker refuses every sandboxed create. A blank name is refused at load:
    # the API server rejects a ``Localhost`` profile with an empty ``localhostProfile``.
    sandbox_app_armor_profile: str | None = Field(default=None, min_length=1)
    # The optional image builder (slice 140). The DEPLOYMENT half of a two-key switch: present ⇒
    # every env whose manifest sets ``imageBuilder`` gets the builder sidecar; absent (default None)
    # ⇒ no env gets one, whatever its manifest says. Authoring key ``kaniko`` — the chart names the
    # block after the executor it carries, while everything the operator and the agent touch (the
    # manifest key, the worker flag, the socket env var) is spelled ``imageBuilder``.
    kaniko: ImageBuilderConfig | None = None
    nodes: dict[str, NodeConfig] = Field(default_factory=dict)  # node-name -> admission cap
    # The admission cap of every node without an entry in ``nodes``, for a deployment that cannot
    # know its node's name. Unset, such a node is refused (D140).
    default_max_environments: int | None = Field(default=None, ge=0)
    default_manifest: DefaultManifestConfig = Field(default_factory=DefaultManifestConfig)
    # The kubeconfig files this deployment projects under ~/.kube (D085), in projection order.
    # Default-empty: a controller declares no cluster of its own, so a deployment that configures
    # nothing projects no kubeconfig file, requires no kubeconfig catalog key and tells the worker
    # about none.
    kubeconfigs: list[KubeconfigConfig] = Field(default_factory=list)
    # The in-pod SSH transport (slice 170). Optional-with-default rather than samba's
    # ``| None``: the block's own ``enabled`` is the switch, so an absent block parses as a
    # disabled transport and every reader gets a ``SshdConfig`` without a None check. The default
    # has to stay a disabled one — the config key ships one release ahead of the chart values that
    # set it (D191), so prd runs on this default in between.
    sshd: SshdConfig = Field(default_factory=SshdConfig)
    # The VS Code tunnel (slice 171), on the ``sshd`` shape for the same reason: the block's own
    # ``enabled`` is the switch, so an absent block parses as a disabled tunnel and every reader
    # gets a ``CodeTunnelConfig`` without a None check. No values file declares it on either
    # stage, so this default is what both deployments actually run on.
    code_tunnel: CodeTunnelConfig = Field(default_factory=CodeTunnelConfig)
    # Optional-with-default so an existing config without the block parses (no chart value sets it).
    timers: TimersConfig = Field(default_factory=TimersConfig)
    # The deployment-wide catalog secrets (slice 232): ``ENV_VAR -> catalog key``, the shape of a
    # manifest's ``secrets``, projected by ``secretKeyRef`` onto EVERY env's dev container and onto
    # no sidecar. A repo manifest declaring the same name — in ``secrets`` or ``env`` — wins for its
    # own env. Every key is required of the catalog as a whole
    # (``podcomposer.required_catalog_keys``). The names are refused at startup by
    # :func:`assert_deployment_env_names`. Default-empty: prd runs on it until the stage
    # values declare the map.
    secrets: dict[str, str] = Field(default_factory=dict)
    # The deployment-wide plain environment (slice 236), ``secrets``' sibling for a value that is
    # no secret: ``ENV_VAR -> literal value``, projected as a plain value onto EVERY env's dev
    # container and onto no sidecar. A repo manifest declaring the same name — in ``env`` or
    # ``secrets`` — wins for its own env. The names are refused at startup by
    # :func:`assert_deployment_env_names`. Default-empty (D191): the key ships one release ahead of
    # the stage values that set it.
    env: dict[str, str] = Field(default_factory=dict)

    @field_validator("digest_registries")
    @classmethod
    def _validate_digest_registries(
        cls, value: list[DigestRegistryConfig]
    ) -> list[DigestRegistryConfig]:
        hosts = [entry.host for entry in value]
        repeated = sorted({host for host in hosts if hosts.count(host) > 1})
        if repeated:
            raise ValueError(f"digestRegistries declares {', '.join(repeated)} more than once")
        return value

    @field_validator("kubeconfigs")
    @classmethod
    def _validate_kubeconfigs(cls, value: list[KubeconfigConfig]) -> list[KubeconfigConfig]:
        # Each entry becomes a pod volume named after its catalog key and a subPath mount at
        # ``~/.kube/<file>``, so a repeated key or file name composes a pod the API server refuses,
        # a catalog key that is no Kubernetes volume name composes one it refuses on every env, and
        # a ``file`` carrying a path separator mounts outside ~/.kube. A grant naming a field the
        # manifest's own ``capabilities`` declares can never be authored as a grant — the manifest
        # parses it as that field — so the entry would sit on its deployment default forever.
        # Refused at load, where the deployment's own declaration is the thing at fault.
        problems: list[str] = []
        for entry in value:
            if "/" in entry.file or entry.file in {"", ".", ".."}:
                problems.append(f"file {entry.file!r} is not a bare file name")
            if not (len(entry.catalog_key) <= 63 and DNS1123_LABEL.fullmatch(entry.catalog_key)):
                problems.append(
                    f"catalogKey {entry.catalog_key!r} is no Kubernetes volume name (a DNS-1123 "
                    "label: lowercase alphanumerics and '-', starting and ending alphanumeric, "
                    "≤63 chars)"
                )
            if entry.grant is not None and entry.grant.name in _RESERVED_GRANT_NAMES:
                problems.append(
                    f"grant name {entry.grant.name!r} is reserved by the manifest's own "
                    f"capabilities ({', '.join(sorted(_RESERVED_GRANT_NAMES))}) and could never "
                    "be overridden by an env"
                )
        declared = (
            ("file", [e.file for e in value]),
            ("catalogKey", [e.catalog_key for e in value]),
        )
        for key, names in declared:
            for name in sorted({n for n in names if names.count(n) > 1}):
                problems.append(f"{key} {name!r} is declared by more than one entry")
        if problems:
            raise ValueError("; ".join(problems))
        return value

    @field_validator("external_base_url")
    @classmethod
    def _validate_external_base_url(cls, value: str) -> str:
        # Permissive on purpose (D5/D089): accept http or https, allow a port and a path, but
        # refuse an empty/scheme-less/host-less value so a malformed chart value (e.g.
        # "kubecoder.example.com") refuses startup rather than silently minting a broken,
        # non-tappable link. Do NOT mutate the value here — tunnel_open_url already rstrips at use.
        candidate = value.strip()
        for scheme in ("http://", "https://"):
            if candidate.startswith(scheme):
                host = candidate[len(scheme) :].split("/", 1)[0]
                if host:
                    return value
                break
        raise ValueError(
            "externalBaseUrl must be an http(s) origin with a host"
            " (e.g. https://kubecoder.example.com);"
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
            " (e.g. http://kubecoder-controller.kubecoder.svc.cluster.local:8080);"
            f" got {value!r}"
        )

    def profile(self, name: str | None) -> ProfileConfig:
        """Resolve a profile by name, falling back to the default. Raises KeyError for an unknown
        explicit name — which no manifest reaches: ``podcomposer.validate_catalog_names`` refuses an
        unknown ``profile`` at the head of ``compose``, so what arrives here is either a known name
        or ``None``. The default name itself is checked against ``profiles`` at config load, so the
        fallback cannot miss either. The projection does not call this at all — it resolves a name
        for itself in ``store._composed_profile_name``, then indexes ``profiles`` with a name it has
        just proven present."""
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

    def ssh_open_url(self, env_id: str) -> str:
        """The https link the controller surfaces for the SSH transport (D089's shape, a second
        route beside the tunnel's): ``<external_base_url>/environments/<env_id>/ssh/open``. It
        307-redirects to the raw ``vscode://vscode-remote/ssh-remote+ubuntu@…`` deep link, so the
        raw value never reaches a consumer. Trailing-slash-safe and import-free like
        :meth:`tunnel_open_url`."""
        base = self.external_base_url.rstrip("/")
        return f"{base}/environments/{env_id}/ssh/open"

    def logs_redirect_url(self, env_id: str) -> str | None:
        """The **source** link the controller surfaces on the env snapshot for the env's container
        logs: ``<external_base_url>/logs/<env_id>``, or ``None`` when no ``headlampLogsUrl``
        template is configured (D171).

        Pairs with :meth:`headlamp_logs_link`, and the names say which end is which: this is the
        SOURCE — our own route, derived and handed to consumers, so no consumer configures or
        assembles it — while ``headlamp_logs_link`` is the TARGET that route resolves to (the
        operator's Headlamp). The None rule is the same on both ends *on purpose*: unconfigured ⇒
        ``GET /logs/{envId}`` 404s, so the snapshot must not advertise a link that would 404.
        Keeping the "is this redirect usable" test in one place is why the rule lives here rather
        than at the projection seam.

        Trailing-slash-safe like ``tunnel_open_url`` — the ``rstrip("/")`` guarantees no ``//``
        before ``/logs/``. A pure string method (no imports) so the projection reuses it without an
        import cycle."""
        if self.headlamp_logs_url is None:
            return None
        base = self.external_base_url.rstrip("/")
        return f"{base}/logs/{env_id}"

    def headlamp_logs_link(self, env_id: str) -> str | None:
        """The **target** the ``GET /logs/{envId}`` redirect resolves to — the operator's real
        Headlamp container-logs link for ``env_id`` — or ``None`` when no template is configured,
        in which case that route returns a bare 404 (D171).

        The single place the target is built. Substitution only: the template is opaque and
        operator-owned, so a value carrying no ``{env_id}`` token yields itself and is redirected to
        verbatim. This value is deliberately server-side-only — it is never surfaced on the env
        snapshot, so the unbounded deep link never reaches a consumer's rendered message. The link
        consumers see is :meth:`logs_redirect_url`."""
        if self.headlamp_logs_url is None:
            return None
        return self.headlamp_logs_url.replace("{env_id}", env_id)

    @property
    def manual_url(self) -> str:
        """The operator manual's public address: ``<external_base_url>/help/``. Derived, never a
        key of its own — the manual is served by the controller pod's own ``manual`` sidecar under
        that path, so any deployment's manual lives at this address by construction. Stamped onto
        every env pod as ``KUBECODER_MANUAL_URL`` and rendered by the bot's Deployment from the
        same ``externalBaseUrl``. Trailing-slash-safe like :meth:`tunnel_open_url`."""
        base = self.external_base_url.rstrip("/")
        return f"{base}/help/"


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


def sidecar_memory_limit(entry: ServiceConfig | ToolchainConfig) -> str:
    """A catalog service's or toolchain's sidecar memory limit, published on `GET /catalog`.
    Presence is guaranteed by the startup assertion, so this never returns None for a loaded
    config."""
    limit = container_memory_limit(entry.container)
    assert limit is not None  # enforced by assert_memory_limits at load
    return limit


def assert_memory_limits(config: ControllerConfig) -> None:
    """Startup guards: every profile/service/toolchain container YAML must set
    ``resources.limits.memory``, AND no toolchain container may declare ``command`` or ``args``
    (slice 125 — the composer authors the exec-daemon argv for every tool sidecar, so a curated
    keep-alive would fight it and silently leave the container unreachable by ``cexec``). A
    violation of either refuses startup with a single :class:`ConfigError`."""
    missing_memory: list[str] = []
    declared_command: list[str] = []
    for name, profile in config.profiles.items():
        if container_memory_limit(profile.main_container) is None:
            missing_memory.append(f"profile {name!r} mainContainer")
    for name, service in config.services.items():
        if container_memory_limit(service.container) is None:
            missing_memory.append(f"service {name!r} container")
    for name, toolchain in config.toolchains.items():
        if container_memory_limit(toolchain.container) is None:
            missing_memory.append(f"toolchain {name!r} container")
        for key in ("command", "args"):
            if key in toolchain.container:
                declared_command.append(f"toolchain {name!r} container {key}")
    # The samba sidecar's resources (D139): wrap in a container-shaped dict so the same extractor
    # applies. Only checked when the block is present (absent samba = no sidecar to admit).
    if (
        config.samba is not None
        and container_memory_limit({"resources": config.samba.resources}) is None
    ):
        missing_memory.append("samba container")
    # The image builder's resources (slice 140), same wrap as samba: the block carries no raw
    # container dict, so the composer books its memory request at 0 off a limit that must be there.
    # Only checked when the block is present (absent ⇒ no builder to admit in any env).
    if (
        config.kaniko is not None
        and container_memory_limit({"resources": config.kaniko.resources}) is None
    ):
        missing_memory.append("kaniko container")
    problems: list[str] = []
    if missing_memory:
        problems.append(
            "container memory limits are mandatory (resources.limits.memory); missing on: "
            + ", ".join(missing_memory)
        )
    if declared_command:
        problems.append(
            "toolchain containers must not declare command or args (the controller composes the "
            "exec daemon as the container command); declared on: " + ", ".join(declared_command)
        )
    if problems:
        raise ConfigError("; ".join(problems))


def assert_profile_env_names(config: ControllerConfig) -> None:
    """Startup guards: no profile ``env`` entry may name a variable the platform owns, repeat a
    name within its own profile, or use a name that is not a valid POSIX environment-variable
    name (D167). A violation of any of the three refuses startup with a single
    :class:`ConfigError`.

    This is R4's profile half, and it is the whole of it: the reused ``ManifestEnv`` model
    validates only the pair's shape (the manifest level's rules live on its parent ``Manifest``),
    so nothing is inherited by reusing it. The two shared rules are IMPORTED from
    ``kubecoder_contracts`` rather than restated — one definition backs both authoring levels, so
    a platform variable minted later cannot be reserved at one level and shadowable at the other.

    Offenders accumulate per rule and are reported together: an operator fixing chart values wants
    every offending entry in one message, not one more per redeploy.
    """
    invalid_names: list[str] = []
    platform_names: list[str] = []
    duplicate_names: list[str] = []
    for name, profile in config.profiles.items():
        seen: set[str] = set()
        for entry in profile.env:
            label = f"profile {name!r} env {entry.name!r}"
            # Each rule is checked independently so one entry can report against more than one —
            # the point of accumulating is to show the operator everything wrong in one pass.
            if not is_valid_env_var_name(entry.name):
                invalid_names.append(label)
            if is_platform_env_name(entry.name):
                platform_names.append(label)
            if entry.name in seen:
                duplicate_names.append(label)
            seen.add(entry.name)
    problems: list[str] = []
    if invalid_names:
        problems.append(
            "profile env names must be valid POSIX environment-variable names (a letter or '_', "
            "followed by letters, digits and '_'); invalid: " + ", ".join(invalid_names)
        )
    if platform_names:
        problems.append(
            "profile env names owned by the platform cannot be declared (the "
            f"{PLATFORM_ENV_PREFIX!r} prefix is reserved by D106, and the platform sets a fixed "
            "set of unprefixed names); offending: " + ", ".join(platform_names)
        )
    if duplicate_names:
        problems.append("duplicate profile env names: " + ", ".join(duplicate_names))
    if problems:
        raise ConfigError("; ".join(problems))


def assert_profile_home_overlays(config: ControllerConfig) -> None:
    """Startup guard: every profile's ``homeOverlays`` must be a list the composer can realize with
    no manifest and no toolchain beside it — each entry a single direct child directory of the home
    (the manifest's rule, :func:`kubecoder_contracts.is_valid_home_overlay`), and the list as a
    whole passing the composer's derived-volume-name rules
    (:func:`podcomposer.home_overlay_problem`): a DNS-1123 volume name, no collision with a built-in
    home tier, no two entries deriving one volume. A verbatim built-in persistent dir is a dedup and
    loads. Every offending profile is reported in one :class:`ConfigError`.

    Both rule sets are imported, never restated, so load and compose cannot drift: a profile that
    loads is one no environment on it is refused for on its own, and the recovery pod, composed
    with the default profile's overlays and nothing else, always composes.
    """
    # Imported here: ``podcomposer`` imports this module.
    from .podcomposer import home_overlay_problem

    problems: list[str] = []
    for name, profile in config.profiles.items():
        source = f"profile {name!r}"
        invalid = [entry for entry in profile.home_overlays if not is_valid_home_overlay(entry)]
        if invalid:
            problems.append(
                f"{source} home overlays must each be a single home-relative directory name (not "
                "absolute, not containing '/', not '.' or '..', not empty/blank); invalid: "
                + ", ".join(repr(entry) for entry in invalid)
            )
            continue
        problem = home_overlay_problem([(entry, source) for entry in profile.home_overlays])
        if problem is not None:
            problems.append(problem)
    if problems:
        raise ConfigError("; ".join(problems))


def assert_service_secret_env_names(config: ControllerConfig) -> None:
    """Startup guards on every ``ServiceConfig.secrets`` key, which is projected verbatim as a
    service sidecar's env var name: it must be a valid POSIX environment-variable name, and it must
    not repeat a name the same entry's container ``env`` already declares. Neither a ``secrets``
    key nor a container ``env`` name may carry the ``KUBECODER_`` prefix (D106): the composer sets
    ``KUBECODER_ENVIRONMENT_ID`` on every service sidecar, and that is the one platform variable a
    service holds — a catalog entry can neither replace it, duplicate it, nor add another.

    Refused HERE rather than at pod-create time: a malformed name would otherwise be rejected by the
    API server when the env pod is applied, turning an operator's chart typo into a per-environment
    bring-up failure instead of a config the controller declines to start on. Same reasoning, and
    the same shared ``is_valid_env_var_name`` predicate, as the manifest's own ``secrets`` half
    (``Manifest._validate_secrets``, D134).

    The collision rule exists because the API server does NOT refuse the second offence: the
    composer appends the ``secretKeyRef`` entries after the container's own ``env``, and a container
    carrying one name twice is accepted with the last entry winning — the authored plain value
    silently replaced. :func:`assert_profile_env_names` refuses a repeat within its own scope for
    the same reason.

    The catalog KEY (the value) carries no shape rule at all: it names a key of the catalog
    Secret, and one that Secret lacks refuses the environments that select this service at their
    next transition (``podcomposer.validate_catalog_names``) — never the controller at startup. The
    catalog is live and this load is not: checking it here would turn an operator's key removal into
    a controller that will not boot.

    The container's ``env`` is raw and unvalidated (D029): a non-mapping entry — a bare scalar where
    the chart meant a name/value pair — carries no name for the collision rule to read, so it is
    refused here and named.

    Offenders accumulate, like :func:`assert_profile_env_names`'s do — one message per redeploy, not
    one more per fix."""
    invalid: list[str] = []
    shadowed: list[str] = []
    malformed_env: list[str] = []
    platform: list[str] = []
    for name, service in config.services.items():
        container_env: set[str | None] = set()
        for entry in service.container.get("env") or []:
            if isinstance(entry, dict):
                env_name = entry.get("name")
                container_env.add(env_name)
                if isinstance(env_name, str) and env_name.startswith(PLATFORM_ENV_PREFIX):
                    platform.append(f"service {name!r} container env {env_name!r}")
            else:
                malformed_env.append(f"service {name!r} container env entry {entry!r}")
        for env_var in service.secrets:
            label = f"service {name!r} secret {env_var!r}"
            if not is_valid_env_var_name(env_var):
                invalid.append(label)
            if env_var.startswith(PLATFORM_ENV_PREFIX):
                platform.append(label)
            if env_var in container_env:
                shadowed.append(label)
    problems: list[str] = []
    if malformed_env:
        problems.append(
            "a service container's env entries must be name/value mappings; malformed: "
            + ", ".join(malformed_env)
        )
    if platform:
        problems.append(
            f"a service cannot declare a {PLATFORM_ENV_PREFIX!r} env var (the prefix is reserved "
            "by D106, and the controller sets KUBECODER_ENVIRONMENT_ID on every service sidecar); "
            "offending: " + ", ".join(platform)
        )
    if invalid:
        problems.append(
            "service secret names must be valid POSIX environment-variable names (a letter or '_', "
            "followed by letters, digits and '_'); invalid: " + ", ".join(invalid)
        )
    if shadowed:
        problems.append(
            "a service secret cannot repeat a name the same container's own env declares (the "
            "projected secretKeyRef would silently replace that value); offending: "
            + ", ".join(shadowed)
        )
    if problems:
        raise ConfigError("; ".join(problems))


def assert_deployment_env_names(config: ControllerConfig) -> None:
    """Startup guards on every name the deployment-wide ``env`` and ``secrets`` maps declare, each
    projected verbatim as a dev-container env var name on every environment: it must be a valid
    POSIX environment-variable name, it must not be a name the platform owns, it must not repeat a
    name some profile's ``env`` declares, and it must not be declared by both maps.

    The platform rule is the one :func:`assert_profile_env_names` applies, imported from
    ``kubecoder_contracts``: the composer appends these entries after the platform block, and the
    API server accepts a container carrying one name twice with the last entry winning — so a
    platform name here would silently replace ``HOME``, ``GH_TOKEN`` or a ``KUBECODER_`` variable.
    A profile ``env`` name, or a name in both maps, is the deployment declaring one variable twice,
    refused for the same reason :func:`assert_service_secret_env_names` refuses a service secret
    shadowing its container's own ``env``. A repo manifest's names are not checked here: the repo's
    declaration wins for its own env (``podcomposer.PodComposer._deployment_env`` and
    ``_deployment_secrets``).

    The catalog KEY is not checked here, for the reason
    :func:`assert_service_secret_env_names` gives. Offenders accumulate into one message."""
    profile_env: dict[str, list[str]] = {}
    for name, profile in config.profiles.items():
        for entry in profile.env:
            profile_env.setdefault(entry.name, []).append(name)
    invalid: list[str] = []
    platform: list[str] = []
    shadowed: list[str] = []
    labelled = [(f"env {name!r}", name) for name in config.env]
    labelled += [(f"secret {name!r}", name) for name in config.secrets]
    for label, env_var in labelled:
        if not is_valid_env_var_name(env_var):
            invalid.append(label)
        if is_platform_env_name(env_var):
            platform.append(label)
        if env_var in profile_env:
            profiles = ", ".join(repr(name) for name in profile_env[env_var])
            shadowed.append(f"{label} (env of profile {profiles})")
    both = [repr(name) for name in config.env if name in config.secrets]
    problems: list[str] = []
    if invalid:
        problems.append(
            "deployment-wide env and secret names must be valid POSIX environment-variable names "
            "(a letter or '_', followed by letters, digits and '_'); invalid: " + ", ".join(invalid)
        )
    if platform:
        problems.append(
            "deployment-wide env and secret names owned by the platform cannot be declared (the "
            f"{PLATFORM_ENV_PREFIX!r} prefix is reserved by D106, and the platform sets a fixed "
            "set of unprefixed names); offending: " + ", ".join(platform)
        )
    if shadowed:
        problems.append(
            "a deployment-wide env or secret name cannot repeat a name a profile's env declares; "
            "offending: " + ", ".join(shadowed)
        )
    if both:
        problems.append(
            "a name cannot be declared by both the deployment-wide env and secrets maps; "
            "offending: " + ", ".join(both)
        )
    if problems:
        raise ConfigError("; ".join(problems))


def assert_sshd_config(config: ControllerConfig, environ: Mapping[str, str]) -> None:
    """Startup guards on the SSH transport (slice 170): an ENABLED ``sshd`` must carry at least one
    ``authorizedKeys`` line, and a ``stepCa`` block must be matched by ``exposure.dnsSuffix``,
    :data:`STEP_CA_PROVISIONER_PASSWORD_ENV` and a :data:`STEP_CA_ROOT_ENV` naming a readable file.
    Every violation refuses startup with a single :class:`ConfigError`.

    Refused here rather than degraded at runtime because a misconfigured transport must not deploy
    quietly: an enabled sshd with no keys composes a listener nobody can authenticate to, and a
    ``stepCa`` missing either half of the signing call would fall back to the bare-host-key path
    (§4.2 step 4) that exists for a CA OUTAGE — the operator would see a working transport and
    never learn the certificate was never even requested. Without a suffix there is no name for a
    certificate to hold. The root is checked on the filesystem
    because a chart that renders the variable empty is byte-identical to a deliberate unset, so
    only the file itself distinguishes a deployment that named its CA from one that did not. Every
    offence is reported together, like the guards above."""
    problems: list[str] = []
    if config.sshd.enabled and not config.sshd.authorized_keys:
        problems.append(
            "sshd.enabled requires a non-empty sshd.authorizedKeys (an sshd with no authorized "
            "keys accepts no one)"
        )
    if config.sshd.step_ca is not None:
        if not config.exposure.dns_suffix:
            problems.append(
                "sshd.stepCa requires exposure.dnsSuffix (an SSH host certificate holds the "
                "environment's DNS name, and an environment has none without a suffix)"
            )
        if not environ.get(STEP_CA_PROVISIONER_PASSWORD_ENV):
            problems.append(
                f"sshd.stepCa requires {STEP_CA_PROVISIONER_PASSWORD_ENV} in the controller's "
                "environment (the provisioner password comes from a Secret, never a config key)"
            )
        root = environ.get(STEP_CA_ROOT_ENV, "").strip()
        if not root:
            problems.append(
                f"sshd.stepCa requires {STEP_CA_ROOT_ENV} in the controller's environment, naming "
                "the CA root certificate the deployment mounts into the controller pod (`step` "
                "has no system-trust fallback, so an unnamed root leaves every environment on an "
                "uncertified host key)"
            )
        elif not Path(root).is_file():
            problems.append(
                f"{STEP_CA_ROOT_ENV}={root!r} does not name an existing file (the deployment "
                "mounts the CA root certificate into the controller pod at that path)"
            )
        elif not os.access(root, os.R_OK):
            problems.append(f"{STEP_CA_ROOT_ENV}={root!r} names a file the controller cannot read")
    if problems:
        raise ConfigError("; ".join(problems))


def load_config(
    path: str | os.PathLike[str] | None = None,
    environ: Mapping[str, str] | None = None,
) -> ControllerConfig:
    """Read + validate the controller config file, enforcing the memory-limit, profile-env,
    profile-home-overlay, service-secret-name and sshd guards."""
    environ = os.environ if environ is None else environ
    config_path = Path(path or environ.get("KUBECODER_CONFIG", DEFAULT_CONFIG_PATH))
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
        raise ConfigError(f"defaultProfile {config.default_profile!r} is not defined in profiles")
    assert_memory_limits(config)
    assert_profile_env_names(config)
    assert_profile_home_overlays(config)
    assert_service_secret_env_names(config)
    assert_deployment_env_names(config)
    assert_sshd_config(config, environ)
    return config


@dataclass(frozen=True)
class FleetAdapter:
    """The north MCP adapter reference a ``fleetAdmin`` environment is composed against (slice 213).

    Resolved once at settings load from the two Deployment variables above, so every site reads one
    answer: the composer, which projects ``url`` as a plain value and ``secret_name`` as a
    ``secretKeyRef`` onto the dev container, and the projection, which warns the environment that
    asked when there is nothing here to hand it."""

    url: str  # the adapter's in-cluster MCP endpoint, carried verbatim
    # The Secret holding the adapter's static bearer, under :data:`FLEET_ADAPTER_SECRET_KEY`.
    secret_name: str


@dataclass(frozen=True)
class Settings:
    """Operational settings from the pod environment (secret-backed where sensitive)."""

    config_path: Path
    namespace: str
    node_name: str | None  # downward API spec.nodeName — the placement node (admission)
    clients: ClientRegistry  # surface ① named clients, one per KUBECODER_CLIENT_TOKEN_<NAME>
    github_token: str | None  # the controller's read-only GitHub token (R5)
    catalog_secret_name: str  # the catalog Secret to secretKeyRef from
    # This controller's deployment identity: a per-process constant, resolved once at settings load
    # (:func:`_resolve_deployment_id`) and never re-read. Deliberately has **no** default — there is
    # no safe static one: a shared literal would make two different deployments compare equal, so
    # the boot roll would find every env's stamp fresh and roll nothing, forever. Every construction
    # site states its id; production has one (:func:`load_settings`), which always resolves a value.
    deployment_id: str
    # The step-ca provisioner password `step` reads when the controller signs an env's SSH host key
    # (slice 170). None ⇒ no signing credential; ``assert_sshd_config`` already refuses startup when
    # that is paired with a configured ``sshd.stepCa``, so the None case here is a transport with no
    # CA configured at all.
    step_ca_provisioner_password: str | None = None
    # The root certificate `step` is handed as `--root` (:data:`STEP_CA_ROOT_ENV`), carried
    # verbatim as the path it is. None ⇒ no root at all; ``assert_sshd_config`` already refuses
    # startup when that is paired with a configured ``sshd.stepCa``, so the None case here is a
    # transport with no CA configured at all.
    step_ca_root: str | None = None
    # The north MCP adapter this deployment can hand a ``fleetAdmin`` environment, or None when it
    # was given no endpoint or no bearer reference. None is the deployment half of the two-key
    # switch reading "cannot provide": an environment that asks still starts, without fleet reach
    # and carrying the warning that names the deployment as the missing half (D199), which is why
    # this resolves to None rather than refusing startup.
    fleet_adapter: FleetAdapter | None = None


def _load_client_registry(environ: Mapping[str, str]) -> ClientRegistry:
    """The named clients this deployment carries: every ``KUBECODER_CLIENT_TOKEN_<NAME>`` holding a
    non-blank value, registered under the lowercased suffix as the client's stable name. An absent
    or blank variable is a client that is not registered rather than a startup error — that is what
    makes revoking one (drop its chart entry, redeploy) a 401 for that client instead of a
    crashloop for the controller, and it keeps the client set a fact about the chart values.

    Blank is not a defensive case: a ``secretKeyRef`` to a key that materialised empty arrives here
    as ``""``, and registering it would admit an empty bearer. The value is otherwise carried
    verbatim — a credential is opaque, so nothing trims or parses it.

    The prefix test is a **discovery** predicate, not a comparison: the name set is open, so what
    follows the prefix is the client's name rather than something to match against. It is therefore
    also true of the bare prefix, which leaves no name at all — that variable is skipped, loudly.
    The name is what the guard logs, what per-client state keys by and what
    :func:`~kubecoder_controller.client_credentials.validate_client_name` already refuses blank on
    the durable half, so registering an unrestricted principal called ``""`` is the one outcome
    this loader must not have."""
    credentials: dict[str, str] = {}
    for name, value in environ.items():
        if not name.startswith(CLIENT_TOKEN_ENV_PREFIX) or not value.strip():
            continue
        client = normalize_client_name(name.removeprefix(CLIENT_TOKEN_ENV_PREFIX))
        if not client:
            logger.warning(
                "ignoring %s: a client's stable name is what follows %s, and this variable leaves "
                "none — no client is registered for it",
                name,
                CLIENT_TOKEN_ENV_PREFIX,
            )
            continue
        credentials[client] = value
    registry = ClientRegistry(credentials)
    if registry.names:
        logger.info("surface ① clients registered: %s", ", ".join(registry.names))
    else:
        logger.warning(
            "no %s* variable is set — surface ① rejects every client bearer until one is",
            CLIENT_TOKEN_ENV_PREFIX,
        )
    return registry


def _resolve_deployment_id(environ: Mapping[str, str]) -> str:
    """This controller's deployment identity (slice 083): the chart stamps the controller pod with
    a ``deployment`` annotation, the checksum of ``controllerConfig``, and the Downward API hands it
    back as ``KUBECODER_DEPLOYMENT_ID``. The value is opaque — compared, never parsed — so it is
    carried verbatim.

    Absent **or blank** → a fresh per-process id. Blank is not a defensive case: a ``fieldRef`` to
    a missing annotation key resolves to the empty string and the pod still starts, so a dropped or
    renamed chart annotation arrives here as ``""`` — and a blank id would equal every other
    deployment's blank id, i.e. roll nothing, forever. Falling back instead degrades the guarantee
    to "roll every env on every controller start": wasteful, but never stale. It degrades loudly
    (the warning below) and never fatally — startup goes on.
    """
    raw = environ.get(DEPLOYMENT_ID_ENV)
    if raw and raw.strip():
        logger.info("controller deployment id %r (from %s)", raw, DEPLOYMENT_ID_ENV)
        return raw
    fallback = f"process-{uuid.uuid4()}"
    logger.warning(
        "%s is unset or blank (check the controller pod's 'deployment' annotation); falling back "
        "to the per-process deployment id %r — every env will be restarted on every controller "
        "start",
        DEPLOYMENT_ID_ENV,
        fallback,
    )
    return fallback


def _resolve_fleet_adapter(environ: Mapping[str, str]) -> FleetAdapter | None:
    """The adapter reference this deployment carries, or None when it carries none.

    Both variables must hold a non-blank value. Blank is not a defensive case: a chart that renders
    either from an empty value hands over ``""``, which names no endpoint and no Secret, and a
    ``secretKeyRef`` composed against ``""`` would fail the pod at apply — so an emptied variable
    reads as the deployment half being absent, exactly like an unset one.

    Absent is a legitimate deployment, not an error: it is a stage whose chart predates the values,
    and every environment on it composes as it always did. The log line is what makes the state
    visible before an environment asks for the capability and gets the warning instead."""
    url = environ.get(FLEET_ADAPTER_URL_ENV, "").strip()
    secret_name = environ.get(FLEET_ADAPTER_SECRET_ENV, "").strip()
    if not url or not secret_name:
        logger.info(
            "%s / %s are not both set — this deployment cannot provide the fleetAdmin capability, "
            "and an environment asking for it starts without fleet reach",
            FLEET_ADAPTER_URL_ENV,
            FLEET_ADAPTER_SECRET_ENV,
        )
        return None
    logger.info("fleetAdmin adapter %s, bearer from Secret %r", url, secret_name)
    return FleetAdapter(url=url, secret_name=secret_name)


def load_settings(environ: Mapping[str, str] | None = None) -> Settings:
    environ = os.environ if environ is None else environ
    return Settings(
        config_path=Path(environ.get("KUBECODER_CONFIG", DEFAULT_CONFIG_PATH)),
        namespace=environ.get("KUBECODER_NAMESPACE", "kubecoder-prd"),
        node_name=environ.get("KUBECODER_NODE_NAME"),
        clients=_load_client_registry(environ),
        github_token=environ.get("KUBECODER_GITHUB_TOKEN"),
        catalog_secret_name=environ.get("KUBECODER_CATALOG_SECRET", "kubecoder-secret-catalog"),
        deployment_id=_resolve_deployment_id(environ),
        step_ca_provisioner_password=environ.get(STEP_CA_PROVISIONER_PASSWORD_ENV),
        # Blank collapses to unset: a chart that renders this from an empty value hands over "",
        # which names no file. Both are refused beside a configured `sshd.stepCa`
        # (`assert_sshd_config`), which is what makes an emptied variable a deploy-time failure.
        step_ca_root=environ.get(STEP_CA_ROOT_ENV, "").strip() or None,
        fleet_adapter=_resolve_fleet_adapter(environ),
    )
