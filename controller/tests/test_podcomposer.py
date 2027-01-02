from __future__ import annotations

import copy
import dataclasses
import json
import re
from pathlib import Path, PurePosixPath
from types import SimpleNamespace

import pytest

from kubecoder_contracts import HTTPS_PORTS, RESERVED_PORTS, Manifest, is_platform_env_name
from kubecoder_controller import naming
from kubecoder_controller.config import (
    FLEET_ADAPTER_SECRET_KEY,
    FLEET_ADAPTER_URL_ENV,
    ControllerConfig,
    FleetAdapter,
)
from kubecoder_controller.constants import (
    CATALOG_IMAGE_VOLUMES_ANNOTATION,
    CATALOG_IMAGES_ANNOTATION,
    DEPLOYMENT_ID_ANNOTATION,
    LABEL_ENV_ID,
    LABEL_FRONT_SERVICE,
    LABEL_MANAGED_BY,
    OVERFLOW_LEASE_ANNOTATION,
    env_labels,
)
from kubecoder_controller.errors import ProblemException
from kubecoder_controller.gitclient import repo_slug
from kubecoder_controller.image_digests import PinnedImage
from kubecoder_controller.layout import shared_repo_rel_path
from kubecoder_controller.manifest_reader import ManifestInvalid
from kubecoder_controller.own_address import OwnAddress
from kubecoder_controller.podcomposer import (
    CATALOG_UNAVAILABLE_TITLE,
    CONTROL_PORT,
    EXEC_DAEMON_BINARY,
    FLEET_ADAPTER_TOKEN_ENV_VAR,
    HOME_SEED_NAME,
    IMAGE_BUILDER_CONTAINER_NAME,
    IMAGE_BUILDER_SOCKET_ENV_VAR,
    POLICY_RENDER_BINARY,
    POLICY_RENDER_NAME,
    RUN_USER_VOLUME,
    SAMBA_PORT,
    SECRET_FILES_VOLUME_NAME,
    SHARED_TMP_VOLUME,
    SSHD_POD_PORT,
    SYSTEM_PERSISTENT_OVERLAY_DIRS,
    TOOL_ACTIVATION_CONFIG_KEY,
    VSIX_MOUNT_PATH,
    VSIX_VOLUME_NAME,
    WORKER_BIN_DIR,
    WORKER_IMAGE_BUILDER_BIN_DIR,
    WORKER_MOUNT_ROOT,
    WORKER_VOLUME_NAME,
    CatalogUnavailable,
    PodComposer,
    deployment_facility_images,
    persistent_overlay_dirs,
    recovery_manifest,
    required_catalog_keys,
    short_tunnel_name,
    validate_catalog_names,
    validate_home_overlays,
    validate_primary_repo_path,
    validate_shared_repos,
)
from kubecoder_controller.worker_client import CONTROL_PORT as DIALED_CONTROL_PORT

from .conftest import (
    CATALOG_SECRET_NAME,
    IMAGE_BUILDER_CONFIG_BLOCK,
    SAMBA_CONFIG_BLOCK,
    SAMPLE_CATALOG_KEYS,
    SAMPLE_CONFIG,
    SAMPLE_DEPLOYMENT_ID,
    SAMPLE_MANIFEST,
    SECRET_SERVICE_BLOCK,
    SSHD_CONFIG_BLOCK,
    FakeCoreV1,
    _api_exception,
    fake_secret_catalog,
    sample_digest,
)

ENV_ID = "pvginkel-designassistant-abc123"
# What the SAMPLE deployment requires of its catalog: exactly the keys its ``kubeconfigs`` declare.
# Derived from the config the tests compose with, never re-listed, so the two cannot drift.
SAMPLE_REQUIRED_KEYS = required_catalog_keys(ControllerConfig.model_validate(SAMPLE_CONFIG))
# The env's nested on-disk storage root <slug>/envs/<hash> (D122): env-id "…-abc123" splits to
# slug "pvginkel-designassistant" + hash "abc123", so every per-env hostPath resolves under it.
ENV_REL = "pvginkel-designassistant/envs/abc123"

# What a catalog Secret without a key of the deployment's own ends its refusal in. It names no
# program, since what fills the Secret is the deployment's.
CATALOG_KEY_REMEDY = (
    "Add the key to that Secret, or check that whatever fills the Secret has synced it."
)

# A minimal valid tool declaration (the slice-016 contract applies command=["cat"]/tty=True and
# enforces resources.limits.memory).
_TOOL = {
    "name": "esp-idf",
    "image": "registry:5000/esp-idf:latest",
    "resources": {"limits": {"memory": "1Gi"}},
}

# An inline tool with a name that does NOT collide with the 'esp-idf' catalog toolchain, so a
# manifest can carry both an inline tool and a {use: esp-idf} selector at once (slice 054).
_TOOL_RENAMED = {**_TOOL, "name": "esp-idf-tool"}


def _compose():
    config = ControllerConfig.model_validate(SAMPLE_CONFIG)
    manifest = Manifest.model_validate(SAMPLE_MANIFEST)
    composer = PodComposer(config, "kubecoder-prd", fake_secret_catalog(), SAMPLE_DEPLOYMENT_ID)
    return composer.compose(
        ENV_ID,
        "pvginkel/DesignAssistant",
        manifest,
        "control-tok",
        f"{ENV_ID}.self-tok",
        "checksum-key",
        None,
        catalog_names=composer.catalog_names(),
    )


def _compose_manifest(
    manifest_dict, *, config_dict=None, catalog=None, fleet_adapter=None, images=None
):
    """Compose ``manifest_dict``. ``catalog`` overrides the live admissible-name source — pass a
    ``fake_secret_catalog(...)`` to model a catalog that is missing a key, empty, or unreadable.
    ``fleet_adapter`` is the deployment half of the ``fleetAdmin`` switch; the default None models
    a deployment that was handed no adapter endpoint or bearer reference. ``images`` is the
    bring-up's digest resolution (D274); None composes every reference as written."""
    config = ControllerConfig.model_validate(config_dict or SAMPLE_CONFIG)
    manifest = Manifest.model_validate(manifest_dict)
    composer = PodComposer(
        config,
        "kubecoder-prd",
        catalog if catalog is not None else fake_secret_catalog(),
        SAMPLE_DEPLOYMENT_ID,
        fleet_adapter,
    )
    return composer.compose(
        ENV_ID,
        "pvginkel/DesignAssistant",
        manifest,
        "control-tok",
        f"{ENV_ID}.self-tok",
        "checksum-key",
        None,
        catalog_names=composer.catalog_names(),
        images=images,
    )


def test_short_tunnel_name() -> None:
    name = short_tunnel_name(ENV_ID)
    assert name == "kubecoder-abc123"
    assert len(name) <= 20


def test_env_config_map_is_worker_contract() -> None:
    composed = _compose()
    assert composed.config_map(None)["metadata"]["name"] == f"{ENV_ID}-env"
    env = json.loads(composed.config_map(None)["data"]["env.json"])
    assert env["envId"] == ENV_ID
    assert env["cwd"] == "DesignAssistant"
    assert env["github"]["level"] == "rw"
    assert env["controlPort"] == 44555


def test_env_config_map_carries_the_pods_host_name_and_memory_limit() -> None:
    # What the env is reached at, its DNS name, and the limit the PROFILE this compose sized the dev
    # container with, so the file states what the pod runs under rather than what its manifest asks
    # for today.
    env = json.loads(_compose().config_map(None)["data"]["env.json"])
    assert env["host"] == f"{ENV_ID}.home"
    assert env["dnsName"] == f"{ENV_ID}.home"
    assert env["memoryLimit"] == "8Gi"


def test_env_config_map_carries_the_composed_ports_and_services() -> None:
    # The manifest's application ports and its service sidecars, each with the ports it publishes
    # typed from the catalog entry — a service exposing nothing carries an empty list.
    env = json.loads(_compose().config_map(None)["data"]["env.json"])
    assert env["ports"] == [
        {
            "name": "web",
            "port": 5000,
            "type": "http",
            "url": f"http://{ENV_ID}.home:5000",
        }
    ]
    assert env["services"] == [
        {
            "name": "minio",
            "exposedPorts": [{"port": 9000, "type": "http", "url": f"http://{ENV_ID}.home:9000"}],
            "memoryLimit": "512Mi",
        },
        {"name": "postgres", "exposedPorts": [], "memoryLimit": "1Gi"},
    ]


def test_env_config_map_service_memory_limit_is_the_composed_sidecars() -> None:
    # Slice 253 (R3, D186): each service's `memoryLimit` in env.json is the limit its sidecar
    # carries in the pod spec — the selector's `resources` override where it has one, the
    # catalog's for a bare name — under the service's own name where the catalog names the
    # container otherwise.
    config_dict = copy.deepcopy(SAMPLE_CONFIG)
    config_dict["services"]["edge"] = {
        "container": {
            "name": "edge-proxy",
            "image": "registry:5000/edge:latest",
            "resources": {"limits": {"memory": "256Mi"}},
        }
    }
    composed = _compose_manifest(
        {
            **SAMPLE_MANIFEST,
            "services": [
                {"use": "postgres", "resources": {"limits": {"memory": "4Gi"}}},
                {"use": "edge", "resources": {"limits": {"memory": "256Mi", "cpu": "1"}}},
                "minio",
            ],
        },
        config_dict=config_dict,
    )
    services = json.loads(composed.config_map(None)["data"]["env.json"])["services"]
    limits = {service["name"]: service["memoryLimit"] for service in services}
    assert limits == {"postgres": "4Gi", "edge": "256Mi", "minio": "512Mi"}
    containers = {"postgres": "postgres", "edge": "edge-proxy", "minio": "minio"}
    for service, container in containers.items():
        assert limits[service] == _sidecar(composed, container)["resources"]["limits"]["memory"]


def test_env_config_map_port_urls_come_from_the_projections_derivation() -> None:
    # One derivation for the file the pod reads and the env card the fleet reads (D134): an
    # offloaded http port's URL is the https edge host with no :port, byte-for-byte the
    # front-Service server-name, and a raw L4 port has no URL at all.
    manifest_dict = {
        **SAMPLE_MANIFEST,
        "ports": [
            {"name": "web", "port": 5000, "type": "http", "sslOffload": True},
            {"name": "raw", "port": 6000, "type": "tcp"},
        ],
    }
    env = json.loads(_compose_manifest(manifest_dict).config_map(None)["data"]["env.json"])
    by_name = {p["name"]: p for p in env["ports"]}
    assert (
        by_name["web"]["url"] == f"https://{naming.offload_host(ENV_ID, 'web', dns_suffix='home')}"
    )
    assert by_name["raw"]["url"] is None


def test_env_config_map_samba_flag_follows_the_deployment_block() -> None:
    # Deployment-wide (D139): the flag is true exactly where the block that composes the sidecar
    # is present, so an env file never claims a share its pod does not carry.
    assert json.loads(_compose().config_map(None)["data"]["env.json"])["samba"] is False
    composed = _compose_manifest(
        SAMPLE_MANIFEST,
        config_dict={**copy.deepcopy(SAMPLE_CONFIG), "samba": SAMBA_CONFIG_BLOCK},
    )
    assert json.loads(composed.config_map(None)["data"]["env.json"])["samba"] is True


def test_env_config_map_carries_no_tunnel_where_the_deployment_disabled_it() -> None:
    # Slice 171: with `controllerConfig.codeTunnel.enabled` false — the default SAMPLE_CONFIG runs
    # on — no `codeTunnel` block is composed. The absent block is the wire signal the worker reads
    # for "capability not composed" (409 on the tunnel routes, both setup steps skipped), and it
    # composes as null exactly like the sshd block's absence.
    env = json.loads(_compose().config_map(None)["data"]["env.json"])
    assert env["codeTunnel"] is None


def test_env_config_map_composes_the_tunnel_whatever_the_profile_carries() -> None:
    # An enabled deployment composes the block on EVERY env and the profile has nothing to say
    # about it: a profile carrying nothing but `mainContainer` yields a fully populated block on
    # the deployment's own defaults.
    config_dict = copy.deepcopy(SAMPLE_CONFIG)
    config_dict["codeTunnel"] = {"enabled": True}
    bare = {"mainContainer": config_dict["profiles"]["claude-dev"]["mainContainer"]}
    config_dict["profiles"]["claude-dev"] = bare
    composed = _compose_manifest(SAMPLE_MANIFEST, config_dict=config_dict)
    env = json.loads(composed.config_map(None)["data"]["env.json"])
    assert env["codeTunnel"] == {"autoStart": False, "tunnelName": "kubecoder-abc123"}


def test_env_config_map_tunnel_auto_start_comes_from_the_deployment_block() -> None:
    # `controllerConfig.codeTunnel` is the only authoring level left, and its `autoStart` reaches
    # the worker verbatim.
    config_dict = copy.deepcopy(SAMPLE_CONFIG)
    config_dict["codeTunnel"] = {"enabled": True, "autoStart": True}
    composed = _compose_manifest(SAMPLE_MANIFEST, config_dict=config_dict)
    env = json.loads(composed.config_map(None)["data"]["env.json"])
    assert env["codeTunnel"]["autoStart"] is True
    assert env["codeTunnel"]["tunnelName"] == "kubecoder-abc123"


def test_env_config_map_carries_no_claude_code_block() -> None:
    # The default-session seed left the product: the composer emits no `claudeCode` key at all,
    # so nothing in env.json can ask an environment to auto-seed a `claude` session.
    env = json.loads(_compose().config_map(None)["data"]["env.json"])
    assert "claudeCode" not in env


def test_env_config_map_repo_dirs_primary_only() -> None:
    # CT-03: with no extra repos, repoDirs is just the primary repo's dir name (the last segment
    # of owner/Name — the single source the controller actually clones into).
    env = json.loads(_compose().config_map(None)["data"]["env.json"])
    assert env["repoDirs"] == ["DesignAssistant"]


def test_env_config_map_repo_dirs_with_extras_in_order() -> None:
    # CT-03: extras follow the primary, each path verbatim, in the manifest's list order.
    manifest_dict = {
        **SAMPLE_MANIFEST,
        "repos": [
            {"url": "https://github.com/pvginkel/Other.git", "path": "libs/other"},
            {"url": "https://github.com/netide/Thing.git", "path": "thing"},
        ],
    }
    env = json.loads(_compose_manifest(manifest_dict).config_map(None)["data"]["env.json"])
    assert env["repoDirs"] == ["DesignAssistant", "libs/other", "thing"]


def test_env_config_map_carries_packages() -> None:
    # A manifest declaring apt packages must carry them through to the worker's env.json,
    # so the worker has the names to install (slice 005 LV-01).
    config = ControllerConfig.model_validate(SAMPLE_CONFIG)
    manifest = Manifest.model_validate({**SAMPLE_MANIFEST, "packages": ["cowsay"]})
    composer = PodComposer(config, "kubecoder-prd", fake_secret_catalog(), SAMPLE_DEPLOYMENT_ID)
    composed = composer.compose(
        ENV_ID,
        "pvginkel/DesignAssistant",
        manifest,
        "tok",
        f"{ENV_ID}.self-tok",
        "checksum-key",
        None,
        catalog_names=composer.catalog_names(),
    )
    env = json.loads(composed.config_map(None)["data"]["env.json"])
    assert env["packages"] == ["cowsay"]


def test_env_config_map_packages_empty_by_default() -> None:
    # A manifest with no packages yields an empty list (unchanged behaviour).
    env = json.loads(_compose().config_map(None)["data"]["env.json"])
    assert env["packages"] == []


# --- slice 077: the instruction projection (D147, CT-01/CT-08/CT-09) --------------------


def _instr_config() -> dict:
    """SAMPLE_CONFIG deep-copy with `instructions` on the minio/postgres services + the esp-idf
    toolchain — the shared-catalog blurbs the composer projects into instructionSections."""
    config_dict = copy.deepcopy(SAMPLE_CONFIG)
    config_dict["services"]["minio"]["instructions"] = "MinIO on :9000."
    config_dict["services"]["postgres"]["instructions"] = "Postgres on :5432."
    config_dict["toolchains"]["esp-idf"]["instructions"] = "ESP-IDF toolchain."
    return config_dict


def _inline_tool(name: str, instructions: str = "") -> dict:
    tool = {
        "name": name,
        "image": "registry:5000/tool:latest",
        "resources": {"limits": {"memory": "1Gi"}},
    }
    if instructions:
        tool["instructions"] = instructions
    return tool


def test_env_config_map_projects_preamble_instructions() -> None:
    # CT-01: the env-level preamble.instructions is projected verbatim onto WorkerPreamble (it
    # replaces the retired preamble.facts).
    manifest_dict = {
        **SAMPLE_MANIFEST,
        "preamble": {"instructions": "Use the web port for the UI."},
    }
    env = json.loads(_compose_manifest(manifest_dict).config_map(None)["data"]["env.json"])
    assert env["preamble"]["instructions"] == "Use the web port for the UI."


def test_env_config_map_preamble_instructions_empty_by_default() -> None:
    # An env with no preamble carries the empty-string default.
    env = json.loads(_compose().config_map(None)["data"]["env.json"])
    assert env["preamble"]["instructions"] == ""


def test_env_config_map_instruction_sections_empty_by_default() -> None:
    # An env whose catalog services/tools carry no instructions anywhere → instructionSections is []
    # and preamble.instructions is "".
    env = json.loads(_compose().config_map(None)["data"]["env.json"])
    assert env["instructionSections"] == []
    assert env["preamble"]["instructions"] == ""


def test_env_config_map_instruction_sections_pinned_order() -> None:
    # CT-08/CT-09: the load-bearing order `kc env describe` prints the sections in — services in
    # manifest order, THEN tools in manifest.tools declaration order with inline tools and toolchain
    # selectors interleaved exactly as authored. A selector's blurb is the resolved CATALOG
    # toolchain's instructions (a ToolchainSelector has no instructions field of its own); an inline
    # tool's blurb is its own.
    manifest_dict = {
        **SAMPLE_MANIFEST,
        "services": [{"use": "minio", "expose": [9000]}, "postgres"],
        "tools": [
            _inline_tool("alpha-tool", "alpha does A."),
            {"use": "esp-idf"},
            _inline_tool("omega-tool", "omega does O."),
        ],
    }
    env = json.loads(
        _compose_manifest(manifest_dict, config_dict=_instr_config()).config_map(None)["data"][
            "env.json"
        ]
    )
    assert [(s["name"], s["instructions"]) for s in env["instructionSections"]] == [
        ("minio", "MinIO on :9000."),
        ("postgres", "Postgres on :5432."),
        ("alpha-tool", "alpha does A."),
        ("esp-idf", "ESP-IDF toolchain."),
        ("omega-tool", "omega does O."),
    ]


def test_env_config_map_instruction_sections_omit_empty() -> None:
    # CT-08: only services/tools carrying non-empty instructions get a section; empty ones (a
    # catalog entry, toolchain, or inline tool with "" instructions) contribute NO entry (not an
    # empty body).
    config_dict = copy.deepcopy(SAMPLE_CONFIG)
    config_dict["services"]["minio"]["instructions"] = "MinIO on :9000."
    # postgres service + esp-idf toolchain left without instructions (default "").
    manifest_dict = {
        **SAMPLE_MANIFEST,
        "services": [{"use": "minio", "expose": [9000]}, "postgres"],
        "tools": [_inline_tool("quiet-tool"), {"use": "esp-idf"}],
    }
    env = json.loads(
        _compose_manifest(manifest_dict, config_dict=config_dict).config_map(None)["data"][
            "env.json"
        ]
    )
    assert [s["name"] for s in env["instructionSections"]] == ["minio"]


def test_description_is_not_projected_into_the_pod() -> None:
    # D183: `description` is the operator-facing catalog blurb — DISTINCT from `instructions` (D147)
    # and NEVER projected into the env pod. A populated description on the in-use services + tool
    # must appear NOWHERE in the composed objects (the composer reads only `.instructions`).
    config_dict = copy.deepcopy(SAMPLE_CONFIG)
    blurb = "SENTINEL-catalog-description-must-not-reach-the-pod"
    config_dict["services"]["minio"]["description"] = blurb
    config_dict["services"]["postgres"]["description"] = blurb
    config_dict["toolchains"]["esp-idf"]["description"] = blurb
    manifest_dict = {
        **SAMPLE_MANIFEST,
        "services": [{"use": "minio", "expose": [9000]}, "postgres"],
        "tools": [{"use": "esp-idf"}],
    }
    composed = _compose_manifest(manifest_dict, config_dict=config_dict)
    objects = {**dataclasses.asdict(composed), "config_map": composed.config_map(None)}
    serialized = json.dumps(objects)
    assert blurb not in serialized
    # And specifically nowhere in the instructionSections it DOES project (they carry instructions).
    env = json.loads(composed.config_map(None)["data"]["env.json"])
    assert all(blurb not in s["instructions"] for s in env["instructionSections"])


def test_instruction_sections_same_catalog_blurb_across_envs() -> None:
    # CT-09: service/toolchain instructions are shared-catalog sourced, so the SAME service used in
    # two different envs renders the identical blurb (not a per-env override).
    config_dict = copy.deepcopy(SAMPLE_CONFIG)
    config_dict["services"]["postgres"]["instructions"] = "Postgres on :5432."
    config = ControllerConfig.model_validate(config_dict)
    manifest = Manifest.model_validate(SAMPLE_MANIFEST)
    composer = PodComposer(config, "kubecoder-prd", fake_secret_catalog(), SAMPLE_DEPLOYMENT_ID)

    def _postgres_blurb(env_id: str) -> str:
        env = json.loads(
            composer.compose(
                env_id,
                "pvginkel/DesignAssistant",
                manifest,
                "t",
                f"{env_id}.self-tok",
                "checksum-key",
                None,
                catalog_names=composer.catalog_names(),
            ).config_map(None)["data"]["env.json"]
        )
        return next(
            s["instructions"] for s in env["instructionSections"] if s["name"] == "postgres"
        )

    a = _postgres_blurb("pvginkel-designassistant-aaa111")
    b = _postgres_blurb("pvginkel-designassistant-bbb222")
    assert a == b == "Postgres on :5432."


def test_control_secret_carries_both_tokens_and_the_checksum_key() -> None:
    # TS-02-01 (CT-01): the per-env Secret carries BOTH the control token and the self-action token
    # under distinct keys, the values differ, and the self-action token keeps its env-id prefix.
    # Beside them, in its stored form, the key of the env's secret checksums.
    composed = _compose()
    assert composed.secret["metadata"]["name"] == f"{ENV_ID}-control"
    string_data = composed.secret["stringData"]
    assert set(string_data) == {"controlToken", "selfActionToken"}
    assert string_data["controlToken"] == "control-tok"
    assert string_data["selfActionToken"] == f"{ENV_ID}.self-tok"
    assert string_data["selfActionToken"] != string_data["controlToken"]
    assert string_data["selfActionToken"].startswith(f"{ENV_ID}.")
    assert composed.secret["data"] == {"checksumKey": "checksum-key"}


def test_no_container_receives_the_checksum_key() -> None:
    # A session that held the key could test a guess of a value against the checksums it can read on
    # any pod. Every tool sidecar carries the control Secret's two tokens, so the spread is here.
    manifest = {
        **SAMPLE_MANIFEST,
        "tools": [
            {"use": "esp-idf"},
            {
                "name": "inline",
                "image": "registry:5000/inline:1",
                "resources": {"limits": {"memory": "1Gi"}},
            },
        ],
    }
    composed = _compose_manifest(
        manifest, config_dict={**copy.deepcopy(SAMPLE_CONFIG), "samba": SAMBA_CONFIG_BLOCK}
    )
    spec = composed.pod["spec"]
    assert "checksumKey" not in json.dumps(composed.pod)
    assert "checksum-key" not in json.dumps([composed.pod, composed.config_map(None)])
    # …nor the Secret whole, which would bring the key along unnamed.
    control = f"{ENV_ID}-control"
    assert control not in json.dumps(spec["volumes"])
    for container in (*spec["initContainers"], *spec["containers"]):
        assert control not in json.dumps(container.get("envFrom") or [])


def test_service_ports_and_dns() -> None:
    svc = _compose().service
    assert svc["spec"]["type"] == "LoadBalancer"
    assert svc["metadata"]["annotations"]["dns.webathome.org/hostname"] == f"{ENV_ID}.home"
    assert svc["spec"]["selector"]["homelab.local/env-id"] == ENV_ID
    ports = {p["name"]: p for p in svc["spec"]["ports"]}
    assert "web" in ports  # app port
    assert "minio-9000" in ports  # opted-in service port
    assert "postgres-5432" not in ports  # not exposed
    # TS-03-01: the http app port maps to a single explicit-TCP entry.
    assert ports["web"]["protocol"] == "TCP"
    # TS-03-04: the opted-in minio service port (catalog type http) carries explicit TCP.
    assert ports["minio-9000"]["protocol"] == "TCP"


def test_service_external_traffic_policy_local() -> None:
    # TS-03-05: the env LoadBalancer Service pins externalTrafficPolicy: Local.
    svc = _compose().service
    assert svc["spec"]["externalTrafficPolicy"] == "Local"


def test_service_app_port_protocol_mapping() -> None:
    # TS-03-02 / TS-03-03: each app-port PortType maps to its k8s L4 protocol; tcp/udp splits
    # into two same-number entries with -tcp/-udp names.
    config = ControllerConfig.model_validate(SAMPLE_CONFIG)
    manifest = Manifest.model_validate(
        {
            **SAMPLE_MANIFEST,
            "ports": [
                {"name": "web", "port": 5000, "type": "http"},
                {"name": "sec", "port": 5443, "type": "https"},
                {"name": "raw", "port": 6000, "type": "tcp"},
                {"name": "dgram", "port": 7000, "type": "udp"},
                {"name": "dual", "port": 8000, "type": "tcp/udp"},
            ],
        }
    )
    composer = PodComposer(config, "kubecoder-prd", fake_secret_catalog(), SAMPLE_DEPLOYMENT_ID)
    svc = composer.compose(
        ENV_ID,
        "pvginkel/DA",
        manifest,
        "tok",
        f"{ENV_ID}.self-tok",
        "checksum-key",
        None,
        catalog_names=composer.catalog_names(),
    ).service
    ports = {p["name"]: p for p in svc["spec"]["ports"]}

    assert ports["web"]["protocol"] == "TCP"
    assert ports["sec"]["protocol"] == "TCP"
    assert ports["raw"]["protocol"] == "TCP"
    assert ports["dgram"]["protocol"] == "UDP"
    # tcp/udp → two entries on the same port number, named <base>-tcp / <base>-udp.
    assert "dual" not in ports  # the plain name is not emitted for a split port
    assert ports["dual-tcp"]["protocol"] == "TCP"
    assert ports["dual-tcp"]["port"] == 8000
    assert ports["dual-udp"]["protocol"] == "UDP"
    assert ports["dual-udp"]["port"] == 8000


def test_service_port_protocol_mapping_for_service_ports() -> None:
    # TS-03-02 / TS-03-03 / TS-03-04: an opted-in service port's protocol is looked up from the
    # catalog ServicePort.type — incl. a tcp service port and a tcp/udp service port that splits.
    config = ControllerConfig.model_validate(
        {
            **SAMPLE_CONFIG,
            "services": {
                **SAMPLE_CONFIG["services"],
                "edge": {
                    "container": {
                        "name": "edge",
                        "image": "registry:5000/edge:latest",
                        "resources": {"limits": {"memory": "256Mi"}},
                    },
                    "ports": [
                        {"port": 7100, "type": "udp"},
                        {"port": 7200, "type": "tcp/udp"},
                    ],
                },
            },
        }
    )
    manifest = Manifest.model_validate(
        {
            **SAMPLE_MANIFEST,
            "services": [
                {"use": "postgres", "expose": [5432]},  # catalog type tcp
                {"use": "edge", "expose": [7100, 7200]},
            ],
        }
    )
    composer = PodComposer(config, "kubecoder-prd", fake_secret_catalog(), SAMPLE_DEPLOYMENT_ID)
    svc = composer.compose(
        ENV_ID,
        "pvginkel/DA",
        manifest,
        "tok",
        f"{ENV_ID}.self-tok",
        "checksum-key",
        None,
        catalog_names=composer.catalog_names(),
    ).service
    ports = {p["name"]: p for p in svc["spec"]["ports"]}

    assert ports["postgres-5432"]["protocol"] == "TCP"  # catalog tcp
    assert ports["edge-7100"]["protocol"] == "UDP"  # catalog udp
    # the catalog tcp/udp service port splits into two same-number entries
    assert "edge-7200" not in ports
    assert ports["edge-7200-tcp"]["protocol"] == "TCP"
    assert ports["edge-7200-tcp"]["port"] == 7200
    assert ports["edge-7200-udp"]["protocol"] == "UDP"
    assert ports["edge-7200-udp"]["port"] == 7200


def test_pod_placement_and_security() -> None:
    pod = _compose().pod
    spec = pod["spec"]
    assert spec["securityContext"]["runAsUser"] == 1000
    # CT-01 (#30): the env pod disables kubelet service-link env injection (pod-level, covering the
    # dev container and every service/tool sidecar) so no Docker-link-style vars leak in.
    assert spec["enableServiceLinks"] is False
    terms = spec["affinity"]["nodeAffinity"]["requiredDuringSchedulingIgnoredDuringExecution"][
        "nodeSelectorTerms"
    ][0]["matchExpressions"]
    keys = {t["key"]: t["values"][0] for t in terms}
    assert keys == {"homelab.local/storage": "zpool5", "homelab.local/performance": "high"}
    assert spec["tolerations"][0]["key"] == "homelab.local/performance"
    assert spec["tolerations"][0]["effect"] == "NoSchedule"


_TOLERATIONS = SAMPLE_CONFIG["placement"]["tolerations"]


def _composer_on(node_name: str | None, placement: dict) -> PodComposer:
    config = ControllerConfig.model_validate({**SAMPLE_CONFIG, "placement": placement})
    return PodComposer(
        config,
        "kubecoder-prd",
        fake_secret_catalog(),
        SAMPLE_DEPLOYMENT_ID,
        node_name=node_name,
    )


def _composed_both_ways(composer: PodComposer) -> list[dict]:
    """The pod of SAMPLE_MANIFEST and the recovery floor's: the two ways a pod is composed."""
    repo = "pvginkel/DesignAssistant"
    tokens = ("control-tok", f"{ENV_ID}.self-tok", "checksum-key", None)
    manifest = Manifest.model_validate(SAMPLE_MANIFEST)
    names = composer.catalog_names()
    return [
        composer.compose(ENV_ID, repo, manifest, *tokens, catalog_names=names).pod,
        composer.compose_recovery(ENV_ID, repo, *tokens).pod,
    ]


@pytest.mark.parametrize("placement", [{}, {"nodeAffinity": [], "tolerations": _TOLERATIONS}])
def test_an_empty_placement_binds_the_pod_to_the_controllers_own_node(placement: dict) -> None:
    # Matched by the node object's name, which needs no label on it. One term with one value: the
    # apiserver takes a `matchFields` on `metadata.name` only so, and a second term would be OR'd.
    for pod in _composed_both_ways(_composer_on("node-a", placement)):
        assert pod["spec"]["affinity"] == {
            "nodeAffinity": {
                "requiredDuringSchedulingIgnoredDuringExecution": {
                    "nodeSelectorTerms": [
                        {
                            "matchFields": [
                                {"key": "metadata.name", "operator": "In", "values": ["node-a"]}
                            ]
                        }
                    ]
                }
            }
        }
        assert "nodeName" not in pod["spec"]
        assert pod["spec"]["tolerations"] == placement.get("tolerations", [])


@pytest.mark.parametrize("node_name", [None, ""])
def test_an_empty_placement_composes_no_pod_without_the_controllers_node(
    node_name: str | None,
) -> None:
    composer = _composer_on(node_name, {})
    tokens = ("control-tok", f"{ENV_ID}.self-tok", "checksum-key", None)
    with pytest.raises(ProblemException, match="controller node name is not configured"):
        composer.compose(
            ENV_ID,
            "pvginkel/DesignAssistant",
            Manifest.model_validate(SAMPLE_MANIFEST),
            *tokens,
            catalog_names=composer.catalog_names(),
        )
    with pytest.raises(ProblemException, match="controller node name is not configured"):
        composer.compose_recovery(ENV_ID, "pvginkel/DesignAssistant", *tokens)


@pytest.mark.parametrize("node_name", [None, "node-a"])
def test_a_labelled_placement_never_names_the_controllers_node(node_name: str | None) -> None:
    for pod in _composed_both_ways(_composer_on(node_name, SAMPLE_CONFIG["placement"])):
        required = pod["spec"]["affinity"]["nodeAffinity"][
            "requiredDuringSchedulingIgnoredDuringExecution"
        ]
        [term] = required["nodeSelectorTerms"]
        assert set(term) == {"matchExpressions"}


def test_pod_init_containers() -> None:
    # TS-03-01 (CT-02): service sidecars are native (restartPolicy: Always); the worker is now a
    # read-only ImageVolume (D121), so there is no worker-staging init and the init list ends at
    # home-seed.
    pod = _compose().pod
    inits = {c["name"]: c for c in pod["spec"]["initContainers"]}
    assert inits["minio"]["restartPolicy"] == "Always"
    assert inits["postgres"]["restartPolicy"] == "Always"
    # the retired worker-staging init no longer exists; home-seed is the last fixed init
    assert "worker-app" not in inits
    assert pod["spec"]["initContainers"][-1]["name"] == "home-seed"


def test_no_opt_kc_path_survives_composition() -> None:
    # TS-03-03 (CT-02): the old /opt/kc bundle delivery is gone — the worker is launched from the
    # read-only /opt/kubecoder ImageVolume (D121). Scan the surviving worker-delivery surfaces (the
    # dev args + the worker mountPath); strengthen against a vacuous pass by ALSO asserting the
    # legacy /opt/kubecoder-worker path is absent, so a regression to the old path fails here (m-3).
    pod = _compose().pod
    dev = pod["spec"]["containers"][0]
    dev_mounts = {m["name"]: m["mountPath"] for m in dev["volumeMounts"]}

    dev_args = " ".join(dev["args"])
    worker_mount = dev_mounts["worker"]

    for surface in (dev_args, worker_mount):
        assert "/opt/kc" not in surface, f"/opt/kc survived composition in: {surface!r}"
        assert "/opt/kubecoder-worker" not in surface, f"legacy path survived in: {surface!r}"


def test_service_data_under_sidecars() -> None:
    # TS-03-01 (CT-05): a service with a dataPath gets its env subfolder hostPath-mounted into
    # the sidecar so its data survives a pod restart; the host side now lives under the new
    # sidecars/ parent, while the in-container mount path (data_path) is UNCHANGED. A service
    # without a dataPath stays ephemeral.
    composed = _compose()
    pod = composed.pod
    inits = {c["name"]: c for c in pod["spec"]["initContainers"]}
    vols = {v["name"]: v for v in pod["spec"]["volumes"]}

    # postgres (dataPath set) — hostPath volume under sidecars/ + a matching volumeMount
    assert vols["svc-postgres"]["hostPath"]["path"] == f"/zpool-dev/{ENV_REL}/sidecars/postgres"
    pg_mounts = {m["name"]: m["mountPath"] for m in inits["postgres"]["volumeMounts"]}
    assert pg_mounts["svc-postgres"] == "/var/lib/postgresql/data"  # in-container path unchanged

    # minio (no dataPath) — no persistent volume, no mount (ephemeral)
    assert "svc-minio" not in vols
    assert "volumeMounts" not in inits["minio"]


def test_service_data_dir_is_named_by_the_catalog_key() -> None:
    # The host-side dir is named by the catalog KEY, the only name left once the `subfolder`
    # property is gone (slice 159). `edge` declares its own container name, so the key and the
    # composed container name are distinguishable here.
    composed = _compose_manifest(
        {**SAMPLE_MANIFEST, "services": ["edge"]},
        config_dict={
            **SAMPLE_CONFIG,
            "services": {
                **SAMPLE_CONFIG["services"],
                "edge": {
                    "container": {
                        "name": "edge-sidecar",
                        "image": "registry:5000/edge:latest",
                        "resources": {"limits": {"memory": "256Mi"}},
                    },
                    "dataPath": "/var/lib/edge",
                },
            },
        },
    )

    vols = {v["name"]: v for v in composed.pod["spec"]["volumes"]}
    assert vols["svc-edge"]["hostPath"]["path"] == f"/zpool-dev/{ENV_REL}/sidecars/edge"


def test_home_seed_is_three_dotfiles_seed_once_if_absent() -> None:
    # TS-POD-15 (F7, CT-08): the home-seed init collapses to a 3-file seed-once-if-absent dotfile
    # copy. It seeds exactly .bash_logout/.bashrc/.profile, each guarded by '[ ! -f /shared-home/$f
    # ]' (copy-only-if-absent, never clobber a user edit), drops .npmrc, runs no overlay-copy loop,
    # and mounts home->/shared-home aside (no _SEED_STAGE mounts). .npm-global is never seeded — it
    # left the system list entirely (slice 116).
    pod = _compose().pod
    seed = {c["name"]: c for c in pod["spec"]["initContainers"]}["home-seed"]
    assert seed["image"] == "registry:5000/kube-coder-dev:latest"
    assert seed["securityContext"]["runAsUser"] == 0  # cp -a needs root onto the shared-home mount
    script = seed["command"][-1]
    # exactly the three dotfiles, no .npmrc
    assert "for f in .bash_logout .bashrc .profile;" in script
    assert ".npmrc" not in script
    # copy-only-if-absent guard (never clobber a user-edited dotfile)
    assert '[ -f "/home/ubuntu/$f" ] && [ ! -f "/shared-home/$f" ]' in script
    assert 'cp -a "/home/ubuntu/$f" "/shared-home/$f"' in script
    # NO overlay-copy loop and no .npm-global seeding any more
    assert "for d in" not in script
    assert ".npm-global" not in script
    assert "/seed/" not in script
    assert ".cache" not in script and ".local" not in script
    seed_mounts = {m["name"]: m["mountPath"] for m in seed["volumeMounts"]}
    # the shared home is mounted ASIDE (not over /home/ubuntu) so the image originals show; the
    # shared /tmp rides along for the sticky-bit chmod (asserted in its own test below)
    assert seed_mounts == {"home": "/shared-home", SHARED_TMP_VOLUME: "/shared-tmp"}
    # no overlay (_SEED_STAGE) seed mounts survive
    assert "home-npm-global" not in seed_mounts
    assert "home-local" not in seed_mounts
    # it must NOT mount the shared home over /home/ubuntu, or the image's home is shadowed
    assert "/home/ubuntu" not in set(seed_mounts.values())


def test_home_seed_sets_the_sticky_bit_on_shared_tmp() -> None:
    # Slice 191 (R1): the shared /tmp emptyDir gets the sticky bit from the pod's ONE existing root
    # init — no container is added to the pod. The chmod is `a+t`, which adds that bit and leaves
    # the rest of the mode alone, so fsGroup's setgid survives (2777 -> 3777); a literal `1777`
    # would drop it. The volume is mounted ASIDE at /shared-tmp, so the init's own /tmp is not
    # shadowed, and the chmod targets that staging path.
    seed = _sidecar(_compose(), "home-seed")
    assert seed["securityContext"]["runAsUser"] == 0  # only root can chmod the mount root
    script = seed["command"][-1]
    assert 'chmod a+t "/shared-tmp"' in script
    assert "1777" not in script and "chmod 0" not in script
    seed_mounts = _mounts_map(seed)
    assert seed_mounts[SHARED_TMP_VOLUME] == "/shared-tmp"
    # /run/user keeps today's mode: this init neither mounts nor chmods it (slice 191 ruling)
    assert RUN_USER_VOLUME not in seed_mounts
    assert "/run/user" not in script


def test_the_composer_adds_two_run_to_completion_inits_policy_render_then_home_seed() -> None:
    # The composer's own inits are the policy render and, last, the home seed (whose sticky bit
    # costs no init of its own — slice 191). They are the pod's only REGULAR init containers, at
    # the tail: every other init is a native sidecar, and both have exited before the dev container
    # starts. Their names are the two a manifest tool must not shadow.
    inits = _compose().pod["spec"]["initContainers"]
    init_names = [c["name"] for c in inits]
    assert set(init_names) == {"minio", "postgres", "policy-render", "home-seed"}
    assert init_names[-2:] == ["policy-render", "home-seed"]
    regular = [c["name"] for c in inits if "restartPolicy" not in c]
    assert regular == ["policy-render", "home-seed"]
    assert HOME_SEED_NAME == "home-seed"
    assert POLICY_RENDER_NAME == "policy-render"


def test_dev_container_env_and_mounts() -> None:
    pod = _compose().pod
    dev = pod["spec"]["containers"][0]
    assert dev["args"] == ["/opt/kubecoder/bin/worker"]
    env = {e["name"]: e for e in dev["env"]}

    # control token from the per-env Secret; GH_TOKEN + OPENAI_API_KEY by reference (D031)
    assert env["KUBECODER_CONTROL_TOKEN"]["valueFrom"]["secretKeyRef"] == {
        "name": f"{ENV_ID}-control",
        "key": "controlToken",
    }
    assert env["GH_TOKEN"]["valueFrom"]["secretKeyRef"] == {
        "name": "kubecoder-secret-catalog",
        "key": "github-rw",
    }
    assert env["OPENAI_API_KEY"]["valueFrom"]["secretKeyRef"] == {
        "name": "kubecoder-secret-catalog",
        "key": "openai-api-key",
    }
    assert env["HOME"]["value"] == "/home/ubuntu"
    # TZ projected from config (SAMPLE_CONFIG omits timezone → the Europe/Amsterdam default).
    assert env["TZ"]["value"] == "Europe/Amsterdam"
    # ...and exactly once (the name-keyed dict above would otherwise mask a duplicate entry).
    assert sum(1 for e in dev["env"] if e["name"] == "TZ") == 1
    assert env["VSCODE_CLI_DATA_DIR"]["value"] == "/home/ubuntu/.vscode-cli-data"
    # TS-02-03: worker + cexec on PATH from the ImageVolume bin dir (D121); ~/.local/bin (claude)
    # is retained and the legacy /opt/kubecoder-worker path is gone.
    assert env["PATH"]["value"].startswith("/opt/kubecoder/bin:")
    assert "/home/ubuntu/.local/bin" in env["PATH"]["value"]
    assert "/opt/kubecoder-worker" not in env["PATH"]["value"]
    # TS-02-01 / CT-02 (#31): the env-id is exported as a plain env var (value, not a ref) under
    # the single-prefix name; the old underscore-split name must not remain.
    assert env["KUBECODER_ENVIRONMENT_ID"]["value"] == ENV_ID
    assert "KUBE_CODER_ENVIRONMENT_ID" not in env
    # TS-01-05: no KUBECONFIG env var — each kubeconfig is a standalone file, never merged.
    assert "KUBECONFIG" not in env
    # the two auth env vars went away with the shared-home model (D061)
    assert "KUBECODER_CLAUDE_AUTH_FILE" not in env
    assert "KUBECODER_TUNNEL_AUTH_DIR" not in env

    mounts = {m["name"]: m["mountPath"] for m in dev["volumeMounts"]}
    assert mounts["work"] == "/work"
    # the worker ImageVolume read-only at /opt/kubecoder/bin (D121); no legacy worker-app mount
    worker_mount = next(m for m in dev["volumeMounts"] if m["name"] == "worker")
    assert worker_mount["mountPath"] == "/opt/kubecoder/bin"
    assert worker_mount["readOnly"] is True
    assert "subPath" not in worker_mount
    assert "worker-app" not in mounts
    # the vsix ImageVolume read-only at its ``share`` sibling (slice 104)
    assert mounts["vsix"] == "/opt/kubecoder/share"
    # the single shared home + the three overlay tiers on top of it (all at $HOME/<dir>)
    assert mounts["home"] == "/home/ubuntu"
    assert mounts["home-local"] == "/home/ubuntu/.local"  # ImageVolume
    assert mounts["home-vscode-cli-data"] == "/home/ubuntu/.vscode-cli-data"  # persistent, D088
    # the profile's .cache is a per-env persistent overlay (mounted at $HOME/<dir> the same way)
    assert mounts["home-cache"] == "/home/ubuntu/.cache"
    assert mounts["home-vscode-cli-servers"] == "/home/ubuntu/.vscode-cli-servers"
    # .npm/.npm-global left the system list (slice 116) — a default env mounts neither
    assert "home-npm" not in mounts
    assert "home-npm-global" not in mounts
    assert "claude" not in mounts  # no per-env ~/.claude mount any more


# --- slice 044: worker-private state dir volume + mount + env-var removal (TS-07) -------


def test_state_volume_is_hostpath_under_env_root() -> None:
    # TS-07-01 (CT-07): a volume named 'state' is a hostPath at <zfsHostPath>/<env-id>/state with
    # type DirectoryOrCreate.
    pod = _compose().pod
    vols = {v["name"]: v for v in pod["spec"]["volumes"]}
    assert vols["state"]["hostPath"]["path"] == f"/zpool-dev/{ENV_REL}/state"
    assert vols["state"]["hostPath"]["type"] == "DirectoryOrCreate"


def test_state_mounted_on_dev_container_at_fixed_path() -> None:
    # TS-07-02 (CT-07): the dev container mounts 'state' at the fixed literal
    # /var/lib/kubecoder-worker — writable (no readOnly), no subPath.
    pod = _compose().pod
    dev = pod["spec"]["containers"][0]
    state_mount = next(m for m in dev["volumeMounts"] if m["name"] == "state")
    assert state_mount == {"name": "state", "mountPath": "/var/lib/kubecoder-worker"}
    assert "readOnly" not in state_mount  # writable
    assert "subPath" not in state_mount


def test_state_mounted_only_on_dev_container() -> None:
    # The state dir is the dev container's only — no init/sidecar container mounts it.
    pod = _compose().pod
    dev = pod["spec"]["containers"][0]
    assert any(m["name"] == "state" for m in dev["volumeMounts"])
    for container in pod["spec"].get("initContainers", []):
        assert all(m["name"] != "state" for m in container.get("volumeMounts", []))
    for container in pod["spec"]["containers"][1:]:
        assert all(m["name"] != "state" for m in container.get("volumeMounts", []))


# --- slice 052: per-pod writable /run/kubecoder emptyDir + dev-container mount --------------


def test_run_kubecoder_volume_is_emptydir() -> None:
    # A volume named 'run-kubecoder' is a per-pod emptyDir (so the worker can create
    # /run/kubecoder/env-name despite the dev container being non-root).
    pod = _compose().pod
    vols = {v["name"]: v for v in pod["spec"]["volumes"]}
    assert vols["run-kubecoder"]["emptyDir"] == {}
    assert "hostPath" not in vols["run-kubecoder"]


def test_run_kubecoder_mounted_on_dev_container_at_fixed_path() -> None:
    # The dev container mounts 'run-kubecoder' at the fixed literal /run/kubecoder — writable
    # (no readOnly), no subPath.
    pod = _compose().pod
    dev = pod["spec"]["containers"][0]
    run_mount = next(m for m in dev["volumeMounts"] if m["name"] == "run-kubecoder")
    assert run_mount == {"name": "run-kubecoder", "mountPath": "/run/kubecoder"}
    assert "readOnly" not in run_mount  # writable
    assert "subPath" not in run_mount


def test_run_kubecoder_scope_dev_writable_parity_read_only_others_absent() -> None:
    # slice 119 (#295): the /run/kubecoder scope — the dev container mounts it writable (the
    # worker is the sole writer), the tool-parity sidecar mounts it read-only, and the service
    # sidecars + home-seed init don't mount it at all.
    pod = _compose_manifest({**SAMPLE_MANIFEST, "tools": [_TOOL]}).pod
    dev = pod["spec"]["containers"][0]
    dev_mount = next(m for m in dev["volumeMounts"] if m["name"] == "run-kubecoder")
    assert "readOnly" not in dev_mount  # writable
    for init in pod["spec"]["initContainers"]:
        mounts = [m for m in init.get("volumeMounts", []) if m["name"] == "run-kubecoder"]
        if init["name"] == "esp-idf":  # the tool-parity sidecar
            assert [m["readOnly"] for m in mounts] == [True]
        else:  # minio / postgres / policy-render / home-seed
            assert mounts == [], init["name"]
    for container in pod["spec"]["containers"][1:]:
        assert all(m["name"] != "run-kubecoder" for m in container.get("volumeMounts", []))


# --- D137: the managed policy's per-pod emptyDir — rendered by an init, read-only to the agent --


def _policy_mounts(container: dict) -> list[dict]:
    return [m for m in container.get("volumeMounts", []) if m["name"] == "etc-claude-code"]


def test_etc_claude_code_volume_is_emptydir() -> None:
    # A volume named 'etc-claude-code' is a per-pod emptyDir, which the pod's fsGroup makes
    # writable to the env uid the render runs as; it is unshared per-pod, never a hostPath.
    pod = _compose().pod
    vols = {v["name"]: v for v in pod["spec"]["volumes"]}
    assert vols["etc-claude-code"] == {"name": "etc-claude-code", "emptyDir": {}}


def test_etc_claude_code_mounted_read_only_on_dev_container_at_fixed_path() -> None:
    # The dev container mounts 'etc-claude-code' at the fixed literal /etc/claude-code, READ-ONLY
    # and whole (no subPath): nothing the agent runs can rewrite its own managed policy.
    dev = _compose().pod["spec"]["containers"][0]
    assert _policy_mounts(dev) == [
        {"name": "etc-claude-code", "mountPath": "/etc/claude-code", "readOnly": True}
    ]


def test_etc_claude_code_is_writable_in_the_policy_render_init_alone() -> None:
    # Across the full spread — services, both tool flavours, samba, the image builder — exactly two
    # containers mount the volume: the policy-render init writable, the dev container read-only.
    # The writable mount belongs to a REGULAR init, which has exited when the dev container starts;
    # no container that keeps running, a native sidecar included, holds one, because the pod shares
    # its process namespace and a running container's filesystem is reachable through /proc.
    composed = _compose_pull_policy_spread(SAMPLE_CONFIG)
    spec = composed.pod["spec"]
    assert spec["shareProcessNamespace"] is True
    dev_name = spec["containers"][0]["name"]
    carriers = {
        c["name"]: _policy_mounts(c) for c in _all_containers(composed) if _policy_mounts(c)
    }
    assert carriers == {
        POLICY_RENDER_NAME: [{"name": "etc-claude-code", "mountPath": "/etc/claude-code"}],
        dev_name: [{"name": "etc-claude-code", "mountPath": "/etc/claude-code", "readOnly": True}],
    }
    assert "restartPolicy" not in _sidecar(composed, POLICY_RENDER_NAME)
    assert {c["name"] for c in _all_containers(composed)} >= _PULL_POLICY_SPREAD  # not vacuous


def test_policy_render_init_runs_the_render_as_the_env_uid_on_its_inputs_alone() -> None:
    # The whole container, so anything it gains fails here: the worker's `renderpolicy` mode off
    # the read-only worker ImageVolume, with no arguments, in the dev container's image; no
    # securityContext, so it runs as the pod-level env uid; the env-config ConfigMap and the
    # manual's address as its only inputs — no Secret-backed value, no home, no /work — and the
    # policy volume as its one writable mount. SAMPLE_MANIFEST declares secrets and a GitHub grant,
    # none of which reach it.
    composed = _compose()
    dev = composed.pod["spec"]["containers"][0]
    assert _sidecar(composed, POLICY_RENDER_NAME) == {
        "name": "policy-render",
        "image": dev["image"],
        "command": ["/opt/kubecoder/bin/renderpolicy"],
        "env": [_dev_env_map(composed)["KUBECODER_MANUAL_URL"]],
        "volumeMounts": [
            {"name": "worker", "mountPath": "/opt/kubecoder/bin", "readOnly": True},
            {"name": "env-config", "mountPath": "/etc/kubecoder", "readOnly": True},
            {"name": "etc-claude-code", "mountPath": "/etc/claude-code"},
        ],
    }
    assert SAMPLE_MANIFEST["secrets"]  # the premise: there was something to withhold
    assert composed.pod["spec"]["securityContext"]["runAsUser"] == 1000


def test_policy_render_init_is_the_same_whatever_else_the_pod_composes() -> None:
    # Secrets, secretFiles, kubeconfigs, tools, samba and the image builder change nothing about
    # it: the container the full spread and a secretFiles pod carry is the plain pod's.
    plain = _sidecar(_compose(), POLICY_RENDER_NAME)
    assert _sidecar(_compose_pull_policy_spread(SAMPLE_CONFIG), POLICY_RENDER_NAME) == plain
    assert _sidecar(_compose_secret_files(), POLICY_RENDER_NAME) == plain


def test_worker_image_ships_the_render_mode_the_init_runs() -> None:
    # The init's command and the ship image's link are one contract across two files: the mode is
    # selected by argv[0]'s basename, so the path must be a link the Dockerfile bakes at the root
    # the ImageVolume mounts.
    assert f"{WORKER_BIN_DIR}/renderpolicy" == POLICY_RENDER_BINARY
    links = set(re.findall(r"ln -s worker (\S+)", _WORKER_DOCKERFILE.read_text()))
    assert Path(POLICY_RENDER_BINARY).name in links


def test_exactly_three_composed_containers_override_the_uid_to_root() -> None:
    # The home-seed init, samba and the image builder; the policy-render init is not a fourth.
    composed = _compose_pull_policy_spread(SAMPLE_CONFIG)
    root = {
        c["name"]
        for c in _all_containers(composed)
        if (c.get("securityContext") or {}).get("runAsUser") == 0
    }
    assert root == {HOME_SEED_NAME, "samba", IMAGE_BUILDER_CONTAINER_NAME}
    assert "securityContext" not in _sidecar(composed, POLICY_RENDER_NAME)


def test_the_recovery_pod_renders_its_policy_like_any_other() -> None:
    # The floor is a pod the composer builds, so it carries the same init and the same read-only
    # mount: a recovery env's sessions run under a rendered policy too.
    recovery = _compose_recovery()
    assert _sidecar(recovery, POLICY_RENDER_NAME) == _sidecar(_compose(), POLICY_RENDER_NAME)
    assert [c["name"] for c in recovery.pod["spec"]["initContainers"]] == [
        POLICY_RENDER_NAME,
        HOME_SEED_NAME,
    ]
    assert _policy_mounts(recovery.pod["spec"]["containers"][0]) == [
        {"name": "etc-claude-code", "mountPath": "/etc/claude-code", "readOnly": True}
    ]


def test_kubecoder_status_file_env_var_removed() -> None:
    # TS-07-03 (CT-07): KUBECODER_STATUS_FILE is gone — no state-dir env var is delivered (the
    # worker hard-codes /var/lib/kubecoder-worker; the halves stay decoupled).
    pod = _compose().pod
    dev = pod["spec"]["containers"][0]
    env = {e["name"]: e for e in dev["env"]}
    assert "KUBECODER_STATUS_FILE" not in env
    # No env var carries the state mount path either.
    assert not any(e.get("value") == "/var/lib/kubecoder-worker" for e in dev["env"])


def test_kubecoder_work_root_env_var_retained() -> None:
    # TS-07-04 (CT-07): KUBECODER_WORK_ROOT='/work' is still present (only STATUS_FILE was removed).
    pod = _compose().pod
    dev = pod["spec"]["containers"][0]
    env = {e["name"]: e for e in dev["env"]}
    assert env["KUBECODER_WORK_ROOT"]["value"] == "/work"


def test_dev_env_has_self_action_token_and_controller_url() -> None:
    # TS-02-02 (CT-02): the dev container gets the self-action token as a secretKeyRef env var
    # (KUBECODER_ENV_TOKEN -> the new selfActionToken key) and the controller's in-cluster base URL
    # as a plain value (KUBECODER_CONTROLLER_URL), alongside the unchanged control-token ref.
    config = ControllerConfig.model_validate(SAMPLE_CONFIG)
    pod = _compose().pod
    dev = pod["spec"]["containers"][0]
    env = {e["name"]: e for e in dev["env"]}

    assert env["KUBECODER_ENV_TOKEN"]["valueFrom"]["secretKeyRef"] == {
        "name": f"{ENV_ID}-control",
        "key": "selfActionToken",
    }
    assert env["KUBECODER_CONTROLLER_URL"]["value"] == config.internal_base_url
    assert "valueFrom" not in env["KUBECODER_CONTROLLER_URL"]  # a plain value, not a ref
    # the control-token ref is unchanged and still points at the controlToken key
    assert env["KUBECODER_CONTROL_TOKEN"]["valueFrom"]["secretKeyRef"] == {
        "name": f"{ENV_ID}-control",
        "key": "controlToken",
    }


def test_the_pod_carries_the_manuals_address_as_it_is_when_it_is_composed() -> None:
    # The manual's address reaches the dev container and the policy render as one more KUBECODER_
    # platform var, under KubeCoder's own address. While there is none, neither has the variable,
    # which its readers take as "no pointer"; an empty one they would render.
    config = ControllerConfig.model_validate({**SAMPLE_CONFIG, "externalBaseUrl": ""})
    own = OwnAddress(config, "kubecoder-external")
    composer = PodComposer(
        config,
        "kubecoder-prd",
        fake_secret_catalog(),
        SAMPLE_DEPLOYMENT_ID,
        own_address=own,
    )

    def _manual_entries() -> list[list[dict]]:
        composed = composer.compose(
            ENV_ID,
            "acme/widgets",
            Manifest.model_validate(SAMPLE_MANIFEST),
            "tok",
            f"{ENV_ID}.self-tok",
            "checksum-key",
            None,
            catalog_names=composer.catalog_names(),
        )
        dev = _dev_env_map(composed).values()
        render = _sidecar(composed, POLICY_RENDER_NAME)["env"]
        return [[e for e in env if e["name"] == "KUBECODER_MANUAL_URL"] for env in (dev, render)]

    assert _manual_entries() == [[], []]
    own.observe("192.0.2.10")
    entry = {"name": "KUBECODER_MANUAL_URL", "value": "http://192.0.2.10/help/"}
    assert _manual_entries() == [[entry], [entry]]


def _compose_with_name(name):
    config = ControllerConfig.model_validate(SAMPLE_CONFIG)
    manifest = Manifest.model_validate(SAMPLE_MANIFEST)
    composer = PodComposer(config, "kubecoder-prd", fake_secret_catalog(), SAMPLE_DEPLOYMENT_ID)
    return composer.compose(
        ENV_ID,
        "pvginkel/DesignAssistant",
        manifest,
        "tok",
        f"{ENV_ID}.self-tok",
        "checksum-key",
        name,
        catalog_names=composer.catalog_names(),
    )


def test_dev_env_carries_environment_name_when_set() -> None:
    # TS-03-01 (CT-06): a set display name lands as the KUBECODER_ENVIRONMENT_NAME plain value var,
    # paralleling KUBECODER_ENVIRONMENT_ID.
    pod = _compose_with_name("My Env").pod
    dev = pod["spec"]["containers"][0]
    env = {e["name"]: e for e in dev["env"]}
    assert env["KUBECODER_ENVIRONMENT_NAME"]["value"] == "My Env"
    assert "valueFrom" not in env["KUBECODER_ENVIRONMENT_NAME"]  # a plain value, not a ref
    # the env-id var is unchanged alongside it
    assert env["KUBECODER_ENVIRONMENT_ID"]["value"] == ENV_ID


def test_dev_env_omits_environment_name_when_unset() -> None:
    # TS-03-02 (CT-06/A2a): no name → the env var is OMITTED entirely (never an empty-string value),
    # so the worker leaves the runtime name file absent.
    pod = _compose_with_name(None).pod
    dev = pod["spec"]["containers"][0]
    assert not any(e["name"] == "KUBECODER_ENVIRONMENT_NAME" for e in dev["env"])


def test_dev_container_launches_worker_daemon() -> None:
    # The dev container launches the worker daemon by invoking the binary as ``worker`` (the
    # worker keys on ``basename(argv[0]) == "worker"``), with no ``serve`` argument — so a
    # created env pod starts the worker service. Regression guard against the ``serve`` token
    # creeping back into the composed launch.
    pod = _compose().pod
    dev = pod["spec"]["containers"][0]
    assert dev["args"] == ["/opt/kubecoder/bin/worker"]
    assert "serve" not in dev["args"]


# --- slice 064: the dev container's readiness probe -------------------------------------


def test_dev_container_readiness_probe_is_readyz_on_the_control_port() -> None:
    # The env's readiness signal: the worker's own ``GET /readyz``, 503 until its setup run
    # completes. Whole-dict equality — a dropped or added probe key changes what the kubelet
    # does with a not-ready env pod, so no key here is incidental.
    pod = _compose().pod
    dev = pod["spec"]["containers"][0]
    assert dev["readinessProbe"] == {
        "httpGet": {"path": "/readyz", "port": CONTROL_PORT},
        "initialDelaySeconds": 5,
        "periodSeconds": 5,
        "failureThreshold": 60,
    }
    # The probed port must be the one the worker actually binds — handed to it in
    # KUBECODER_CONTROL_PORT, declared on the container as ``control``, and dialed by the
    # controller itself. worker_client's constant carries only a "must match" comment; this is
    # the assertion behind it, so a one-sided edit reds here instead of in production.
    env = {e["name"]: e for e in dev["env"]}
    assert env["KUBECODER_CONTROL_PORT"]["value"] == str(CONTROL_PORT)
    control = next(p for p in dev["ports"] if p["name"] == "control")
    assert control["containerPort"] == CONTROL_PORT
    assert DIALED_CONTROL_PORT == CONTROL_PORT


def test_kubecoders_own_ports_are_ones_a_repository_cannot_declare() -> None:
    # Every container of a pod shares one network namespace, so a repository's port on a number
    # KubeCoder listens on collides with it; the manifest model refuses the numbers in
    # RESERVED_PORTS (D134). With every part of KubeCoder's own composed and nothing declared, the
    # ports left on the pod and behind its Service are KubeCoder's, so the next one it adds outside
    # the range reds here. The worker's half, for what no pod declares, is ownports_test.go.
    composed = _compose_manifest(
        {"cwd": "Animals", "imageBuilder": True},
        config_dict={
            **SAMPLE_CONFIG,
            "samba": SAMBA_CONFIG_BLOCK,
            "kaniko": IMAGE_BUILDER_CONFIG_BLOCK,
            "sshd": SSHD_CONFIG_BLOCK,
        },
    )
    spec = composed.pod["spec"]
    own = {
        port["containerPort"]
        for container in [*spec["initContainers"], *spec["containers"]]
        for port in container.get("ports", [])
    }
    own |= {port["targetPort"] for port in composed.service["spec"]["ports"]}
    own.add(DIALED_CONTROL_PORT)
    assert own >= {CONTROL_PORT, SSHD_POD_PORT, SAMBA_PORT}  # the walk reached all three

    # The one exception: a file share has 445 everywhere, and a repository may declare it.
    assert {port for port in own if port not in RESERVED_PORTS} == {SAMBA_PORT}
    # None of them is a number that the worker is given for the HTTPS of a repository's port.
    assert not own & set(HTTPS_PORTS)


def test_dev_container_readiness_tolerates_a_slow_first_setup() -> None:
    # A first setup on a cold env clones repos and installs toolchains, and /readyz answers 503
    # throughout. Nothing may kill the container over that: the composer adds a readiness probe
    # and no liveness or startup probe, so a slow setup only leaves the pod's Ready condition
    # false (which is what the controller reads for env readiness, ``live.py``) for as long as it
    # takes. The failureThreshold window is the tolerance AFTER readiness — a stretch of 503s
    # this long before the kubelet pulls the pod out of the front Service.
    dev = _compose().pod["spec"]["containers"][0]
    assert "livenessProbe" not in dev
    assert "startupProbe" not in dev
    probe = dev["readinessProbe"]
    window = probe["initialDelaySeconds"] + probe["failureThreshold"] * probe["periodSeconds"]
    assert window >= 300


def test_dev_container_tz_honors_configured_timezone() -> None:
    # An explicit timezone is projected verbatim into the dev container's TZ env var.
    config_dict = copy.deepcopy(SAMPLE_CONFIG)
    config_dict["timezone"] = "America/New_York"
    pod = _compose_manifest(SAMPLE_MANIFEST, config_dict=config_dict).pod
    dev = pod["spec"]["containers"][0]
    env = {e["name"]: e for e in dev["env"]}
    assert env["TZ"]["value"] == "America/New_York"
    # ...and projected exactly once.
    assert sum(1 for e in dev["env"] if e["name"] == "TZ") == 1


def test_tz_projected_into_dev_container_only() -> None:
    # CT-02 (dev-container-only scope): TZ is projected into the dev container and into NO other
    # composed container. Compose a pod carrying the SAMPLE_MANIFEST services (minio + postgres
    # sidecars) plus a tool sidecar, so every non-dev container — the service sidecars, the tool
    # sidecar, and the home-seed init — is exercised.
    pod = _compose_manifest({**SAMPLE_MANIFEST, "tools": [_TOOL]}).pod
    dev = pod["spec"]["containers"][0]
    assert "TZ" in {e["name"] for e in dev["env"]}
    # Every init container (service sidecars, the tool sidecar, home-seed) is TZ-free.
    for init in pod["spec"]["initContainers"]:
        assert "TZ" not in {e["name"] for e in init.get("env", [])}, init["name"]


def test_pod_volumes_hostpaths() -> None:
    pod = _compose().pod
    vols = {v["name"]: v for v in pod["spec"]["volumes"]}
    assert vols["work"]["hostPath"]["path"] == f"/zpool-dev/{ENV_REL}/work"
    # the shared home is one folder under <zfs-host>/system, NOT per-env
    assert vols["home"]["hostPath"]["path"] == "/zpool-dev/system/home"
    # .local is a k8s ImageVolume mounting the local-home image's root (no subPath)
    assert (
        vols["home-local"]["image"]["reference"] == "registry:5000/kube-coder-dev-local-home:latest"
    )
    # .vscode-cli-data is a per-env persistent hostPath (D088), not an emptyDir; .npm/.npm-global
    # left the system list (slice 116), so a default pod carries no volume for either.
    assert "home-npm" not in vols
    assert "home-npm-global" not in vols
    assert (
        vols["home-vscode-cli-data"]["hostPath"]["path"]
        == f"/zpool-dev/{ENV_REL}/home/.vscode-cli-data"
    )
    assert "emptyDir" not in vols["home-vscode-cli-data"]
    # the worker is now a k8s ImageVolume (reference == images.worker), not a worker-app emptyDir
    assert vols["worker"]["image"]["reference"] == "registry:5000/kubecoder-worker:latest"
    assert "emptyDir" not in vols["worker"]
    assert "worker-app" not in vols
    assert vols["env-config"]["configMap"]["name"] == f"{ENV_ID}-env"
    # the removed per-env claude + _shared hostPaths are gone
    assert "claude" not in vols
    assert "tunnel-shared" not in vols
    assert "claude-shared" not in vols


def test_worker_imagevolume_shape_and_mount() -> None:
    # TS-01-01/TS-01-02 (CT-01): the worker volume is an ImageVolume carrying its reference as
    # written and no ``pullPolicy`` (D274 — the tag picks Kubernetes' default), no subPath,
    # mirroring the local-home ImageVolume shape; its dev mount lands it read-only at
    # /opt/kubecoder/bin (slice 104 — the image root IS the bin directory) with no subPath. The
    # deliberate divergence from the local-home mount: the worker mount carries readOnly: True, the
    # local-home mount none.
    composed = _compose()
    vols = {v["name"]: v for v in composed.pod["spec"]["volumes"]}
    dev = composed.pod["spec"]["containers"][0]

    worker_vol = vols["worker"]
    assert worker_vol["image"] == {"reference": "registry:5000/kubecoder-worker:latest"}
    assert "subPath" not in worker_vol
    # the same {name, image: {reference}} shape as the local-home ImageVolume
    local_vol = vols["home-local"]
    assert set(worker_vol) == set(local_vol)  # both {name, image}
    assert local_vol["image"] == {"reference": "registry:5000/kube-coder-dev-local-home:latest"}

    worker_mount = next(m for m in dev["volumeMounts"] if m["name"] == "worker")
    assert worker_mount == {
        "name": "worker",
        "mountPath": "/opt/kubecoder/bin",
        "readOnly": True,
    }
    assert worker_mount["mountPath"] == WORKER_BIN_DIR
    # ...and that is exactly where the launched binary lives, so args[0] resolves inside the mount
    assert dev["args"] == [f"{worker_mount['mountPath']}/worker"]
    # the local-home mount is unchanged and carries NO readOnly key (the binding divergence)
    local_mount = next(m for m in dev["volumeMounts"] if m["name"] == "home-local")
    assert "readOnly" not in local_mount
    assert "subPath" not in local_mount


def test_vsix_imagevolume_is_dev_only_at_the_share_sibling() -> None:
    # Slice 104 (R2/R3): the packaged extension ships as its OWN ImageVolume — reference
    # images.vsix as written, no pullPolicy (D274), no subPath (silently ignored on this cluster)
    # — mounted read-only at /opt/kubecoder/share, the sibling ../share/extension.vsix the worker
    # resolves off its own executable. Both ends pinned as literals: the mount path is the bin
    # mount's sibling, not the constants agreeing with themselves. It reaches the dev container and
    # NO other container, and no flag gates it — the negative is asserted across the full sidecar
    # spread (services, an inline tool, a toolchain, samba and the home-seed init).
    composed = _compose_manifest(
        {**SAMPLE_MANIFEST, "tools": [_TOOL_RENAMED, {"use": "esp-idf"}]},
        config_dict={**copy.deepcopy(SAMPLE_CONFIG), "samba": SAMBA_CONFIG_BLOCK},
    )
    vols = {v["name"]: v for v in composed.pod["spec"]["volumes"]}
    assert vols[VSIX_VOLUME_NAME] == {
        "name": "vsix",
        "image": {"reference": "registry:5000/kubecoder-vsix:latest"},
    }

    dev = composed.pod["spec"]["containers"][0]
    vsix_mount = next(m for m in dev["volumeMounts"] if m["name"] == VSIX_VOLUME_NAME)
    assert vsix_mount == {
        "name": "vsix",
        "mountPath": "/opt/kubecoder/share",
        "readOnly": True,
    }
    assert vsix_mount["mountPath"] == VSIX_MOUNT_PATH
    # the worker resolves the vsix as its executable's ``../share`` sibling — so the two mounts
    # must be siblings under one parent, which is what makes the Go side need no seam
    assert vsix_mount["mountPath"] == f"{WORKER_MOUNT_ROOT}/share"
    assert WORKER_BIN_DIR == f"{WORKER_MOUNT_ROOT}/bin"

    # nothing else carries it: not a tool sidecar, not samba, not a service sidecar or init
    # container
    spec = composed.pod["spec"]
    for container in [*spec["containers"][1:], *spec["initContainers"]]:
        names = {m["name"] for m in container.get("volumeMounts", [])}
        assert VSIX_VOLUME_NAME not in names, container["name"]


# --- the image builder's client link: below the ship image's root, and on PATH ---------

_WORKER_DOCKERFILE = Path(__file__).resolve().parents[2] / "worker" / "Dockerfile"


def test_dev_path_carries_the_image_builder_client_directory() -> None:
    # ``kaniko`` is the one dispatch symlink the ship image cannot carry at its root, so PATH leads
    # with the mount and the subdirectory it lands in instead — both ahead of everything else.
    entries = _dev_env_map(_compose())["PATH"]["value"].split(":")
    assert entries[:2] == [WORKER_BIN_DIR, WORKER_IMAGE_BUILDER_BIN_DIR]
    assert WORKER_IMAGE_BUILDER_BIN_DIR.startswith(f"{WORKER_BIN_DIR}/")


def test_worker_image_ships_the_kaniko_client_where_the_dev_path_looks_for_it() -> None:
    # The other half of that contract, and why it exists: CI builds this image WITH kaniko, which
    # drops any entry whose last path component is ``kaniko`` while saving a cross-stage dependency
    # and ignore-lists ``/kaniko`` out of every snapshot. A ``ln -s worker kaniko`` in the root
    # chain therefore ships nothing at all — silently, as the deployed dev-286 image proved — so the
    # link is staged under another name and renamed by its own COPY, one directory down. Neither
    # file can show the other's half, hence a test across both.
    text = _WORKER_DOCKERFILE.read_text()

    assert set(re.findall(r"ln -s worker (\S+)", text)) == {
        "cexec",
        "cexecd",
        "kanikod",
        "kc",
        "renderpolicy",
    }

    copies = re.findall(r"^COPY --from=build (\S+) (\S+)$", text, re.MULTILINE)
    src, dest = next((s, d) for s, d in copies if d.rsplit("/", 1)[-1] == "kaniko")
    assert not src.endswith("/kaniko")
    # the image root lands whole at the mount path, so the client's directory in the pod is that
    # mount plus the COPY destination's own directory
    assert f"{WORKER_BIN_DIR}{dest.rsplit('/', 1)[0]}" == WORKER_IMAGE_BUILDER_BIN_DIR


# --- per-env persistent home-overlay tier (D096; TS-01) --------------------------------


def _vols(composed) -> dict[str, dict]:
    return {v["name"]: v for v in composed.pod["spec"]["volumes"]}


def _dev_mounts(composed) -> dict[str, str]:
    dev = composed.pod["spec"]["containers"][0]
    return {m["name"]: m["mountPath"] for m in dev["volumeMounts"]}


_SYSTEM_OVERLAYS = (
    ".vscode-cli-servers",
    ".vscode-server",
    ".vscode-remote-containers",
    ".vscode-cli-data",  # re-tiered to per-env persistent (D088) — the tunnel identity now survives
)


def test_system_overlay_list_is_the_four_vscode_dirs() -> None:
    # The controller builds in only the dirs the worker relies on; .cache is the profile's to
    # declare, not the controller's.
    assert SYSTEM_PERSISTENT_OVERLAY_DIRS == _SYSTEM_OVERLAYS


def test_persistent_overlays_default_system_and_profile_list() -> None:
    # TS-01-01: a manifest with no home_overlays → each system-list dir AND the sample profile's
    # .cache is a hostPath volume at <zfsHost>/<env-id>/home/<dir> (DirectoryOrCreate) mounted at
    # $HOME/<dir>; none is an emptyDir.
    composed = _compose()
    vols = _vols(composed)
    mounts = _dev_mounts(composed)
    for dirname in (*_SYSTEM_OVERLAYS, ".cache"):
        vol = f"home-{dirname.lstrip('.')}"
        assert vols[vol]["hostPath"]["path"] == f"/zpool-dev/{ENV_REL}/home/{dirname}"
        assert vols[vol]["hostPath"]["type"] == "DirectoryOrCreate"
        assert "emptyDir" not in vols[vol]
        assert mounts[vol] == f"/home/ubuntu/{dirname}"
    # the reclaimed npm dirs (slice 116) must not creep back into the default set
    assert "home-npm" not in vols
    assert "home-npm-global" not in vols


def test_persistent_overlays_union_manifest() -> None:
    # TS-01-02: homeOverlays [.gradle, .nuget] → the persistent set is the system list, then the
    # profile's .cache, then .gradle, .nuget (system → profile → manifest declaration order); each
    # a hostPath under <env-id>/home/<dir> mounted at $HOME/<dir>.
    composed = _compose_manifest({**SAMPLE_MANIFEST, "homeOverlays": [".gradle", ".nuget"]})
    vols = _vols(composed)
    mounts = _dev_mounts(composed)
    for dirname in (".gradle", ".nuget"):
        vol = f"home-{dirname.lstrip('.')}"
        assert vols[vol]["hostPath"]["path"] == f"/zpool-dev/{ENV_REL}/home/{dirname}"
        assert mounts[vol] == f"/home/ubuntu/{dirname}"
    # order is system-first, then the profile's, then manifest declaration order
    persistent = [
        v["name"]
        for v in composed.pod["spec"]["volumes"]
        if v["name"].startswith("home-") and "hostPath" in v
    ]
    assert persistent == [
        "home-vscode-cli-servers",
        "home-vscode-server",
        "home-vscode-remote-containers",
        "home-vscode-cli-data",
        "home-cache",
        "home-gradle",
        "home-nuget",
    ]


def test_persistent_overlay_dirs_helper_dedups_and_orders() -> None:
    # The single-source-of-truth helper: system list first, then the profile's entries, then
    # manifest entries not already present, deduplicated across the system list, the profile AND
    # repeats within the manifest, order-preserved. (Signature widened to (manifest, config) —
    # slice 054.)
    config = ControllerConfig.model_validate(SAMPLE_CONFIG)
    manifest = Manifest.model_validate(
        {**SAMPLE_MANIFEST, "homeOverlays": [".cache", ".gradle", ".gradle", ".nuget"]}
    )
    assert persistent_overlay_dirs(manifest, config) == [
        ".vscode-cli-servers",
        ".vscode-server",
        ".vscode-remote-containers",
        ".vscode-cli-data",
        ".cache",
        ".gradle",
        ".nuget",
    ]


def test_persistent_overlays_dedup_profile_entry() -> None:
    # TS-01-03: homeOverlays [.cache] duplicates the profile's entry → exactly ONE .cache volume
    # and ONE .cache mount (no duplicate volume name, which would be an invalid pod).
    composed = _compose_manifest({**SAMPLE_MANIFEST, "homeOverlays": [".cache"]})
    cache_vols = [v for v in composed.pod["spec"]["volumes"] if v["name"] == "home-cache"]
    assert len(cache_vols) == 1
    dev = composed.pod["spec"]["containers"][0]
    cache_mounts = [m for m in dev["volumeMounts"] if m["name"] == "home-cache"]
    assert len(cache_mounts) == 1


def _config_with_profile_overlays(overlays: list[str]) -> dict:
    config_dict = copy.deepcopy(SAMPLE_CONFIG)
    config_dict["profiles"]["claude-dev"]["homeOverlays"] = overlays
    return config_dict


def _with_profile(config_dict: dict, name: str, overlays: list[str]) -> dict:
    """``config_dict`` plus a second profile ``name``: the default's dev container, ``overlays``."""
    config_dict["profiles"][name] = {
        "mainContainer": copy.deepcopy(config_dict["profiles"]["claude-dev"]["mainContainer"]),
        "homeOverlays": overlays,
    }
    return config_dict


def _persistent_volumes(composed) -> list[str]:
    return [
        v["name"]
        for v in composed.pod["spec"]["volumes"]
        if v["name"].startswith("home-") and "hostPath" in v
    ]


def test_profile_overlays_compose_per_env_hostpaths_on_every_home_stack() -> None:
    # A profile's overlays are per-env persistent like the other sources': each a hostPath at
    # <env-id>/home/<dir> (DirectoryOrCreate) mounted at $HOME/<dir> on the dev container and on
    # every tool sidecar, which mounts the same home stack.
    composed = _compose_manifest(
        {**SAMPLE_MANIFEST, "tools": [_TOOL]},
        config_dict=_config_with_profile_overlays([".cache", ".qlty"]),
    )
    vols = _vols(composed)
    sidecar_mounts = _mounts_map(_sidecar(composed, "esp-idf"))
    for dirname in (".cache", ".qlty"):
        vol = f"home-{dirname.lstrip('.')}"
        assert vols[vol]["hostPath"] == {
            "path": f"/zpool-dev/{ENV_REL}/home/{dirname}",
            "type": "DirectoryOrCreate",
        }
        assert _dev_mounts(composed)[vol] == f"/home/ubuntu/{dirname}"
        assert sidecar_mounts[vol] == f"/home/ubuntu/{dirname}"


def test_an_overlay_resolves_to_one_host_dir_whichever_source_declares_it() -> None:
    # Overlays are stored per env by name (D096): a dir composes to the same <env-id>/home/<dir>
    # whether the profile, the manifest or a toolchain declares it, so moving its declaration from
    # one source to another keeps the env's data.
    def host_path(config_dict: dict, manifest_extra: dict, dirname: str) -> str:
        composed = _compose_manifest({**SAMPLE_MANIFEST, **manifest_extra}, config_dict=config_dict)
        return _vols(composed)[f"home-{dirname.lstrip('.')}"]["hostPath"]["path"]

    by_profile = _config_with_profile_overlays([".cache", ".qlty"])
    by_toolchain = _config_with_profile_overlays([])
    by_toolchain["toolchains"]["esp-idf"]["homeOverlays"] = [".qlty"]
    cache = host_path(by_profile, {}, ".cache")
    assert cache == f"/zpool-dev/{ENV_REL}/home/.cache"
    assert cache == host_path(
        _config_with_profile_overlays([]), {"homeOverlays": [".cache"]}, ".cache"
    )
    qlty = host_path(by_profile, {}, ".qlty")
    assert qlty == f"/zpool-dev/{ENV_REL}/home/.qlty"
    assert qlty == host_path(by_toolchain, {"tools": [{"use": "esp-idf"}]}, ".qlty")


def test_a_profile_without_overlays_composes_only_the_system_list() -> None:
    # A profile with no homeOverlays key declares none: an env whose profile, manifest and
    # toolchains name no .cache gets no .cache overlay, and still gets the four VS Code dirs.
    config_dict = copy.deepcopy(SAMPLE_CONFIG)
    del config_dict["profiles"]["claude-dev"]["homeOverlays"]
    config = ControllerConfig.model_validate(config_dict)
    assert config.profiles["claude-dev"].home_overlays == []
    manifest = Manifest.model_validate(SAMPLE_MANIFEST)
    assert persistent_overlay_dirs(manifest, config) == list(_SYSTEM_OVERLAYS)
    composed = _compose_manifest(SAMPLE_MANIFEST, config_dict=config_dict)
    assert _persistent_volumes(composed) == [f"home-{d.lstrip('.')}" for d in _SYSTEM_OVERLAYS]
    assert "home-cache" not in _vols(composed)
    assert "home-cache" not in _dev_mounts(composed)


def test_persistent_overlays_union_system_profile_manifest_toolchain() -> None:
    # The union is system → profile → manifest → toolchain, each name once at its first source:
    # the profile's verbatim system dir, the manifest's repeat of a profile entry and the
    # toolchain's repeats of a profile and a manifest entry are all dedups. The pod's volumes and
    # the dirs storage provisions are that one list.
    config_dict = _config_with_profile_overlays([".cache", ".qlty", ".vscode-server"])
    config_dict["toolchains"]["esp-idf"]["homeOverlays"] = [".espressif", ".qlty", ".gradle"]
    manifest_dict = {
        **SAMPLE_MANIFEST,
        "homeOverlays": [".gradle", ".cache"],
        "tools": [{"use": "esp-idf"}],
    }
    expected = [*_SYSTEM_OVERLAYS, ".cache", ".qlty", ".gradle", ".espressif"]
    config = ControllerConfig.model_validate(config_dict)
    assert persistent_overlay_dirs(Manifest.model_validate(manifest_dict), config) == expected
    composed = _compose_manifest(manifest_dict, config_dict=config_dict)
    assert _persistent_volumes(composed) == [f"home-{d.lstrip('.')}" for d in expected]
    dev_overlays = [
        m for m in _dev_mounts(composed) if m in {f"home-{d.lstrip('.')}" for d in expected}
    ]
    assert dev_overlays == [f"home-{d.lstrip('.')}" for d in expected]


def test_profile_overlays_follow_the_profile_the_env_composes_with() -> None:
    # The profile is the manifest's `profile`, or the default: an env on a second profile takes
    # that profile's overlays and not the default's.
    config = ControllerConfig.model_validate(
        _with_profile(_config_with_profile_overlays([".cache"]), "lean-dev", [".lean"])
    )
    on_lean = Manifest.model_validate({**SAMPLE_MANIFEST, "profile": "lean-dev"})
    on_default = Manifest.model_validate(
        {k: v for k, v in SAMPLE_MANIFEST.items() if k != "profile"}
    )
    assert persistent_overlay_dirs(on_lean, config) == [*_SYSTEM_OVERLAYS, ".lean"]
    assert persistent_overlay_dirs(on_default, config) == [*_SYSTEM_OVERLAYS, ".cache"]


@pytest.mark.parametrize(
    ("entry", "label"),
    [("cache", "manifest"), ("..cache", "manifest"), ("cache", "toolchain 'esp-idf'")],
)
def test_a_different_dotting_of_a_profile_overlay_refuses_the_env(entry: str, label: str) -> None:
    # A manifest's or toolchain's `cache` beside the profile's `.cache` derives the same home-cache
    # volume: the env is refused naming both sources, never composed into a pod with two volumes
    # of one name.
    config_dict = copy.deepcopy(SAMPLE_CONFIG)
    if label == "manifest":
        manifest_dict = {**SAMPLE_MANIFEST, "homeOverlays": [entry]}
    else:
        config_dict["toolchains"]["esp-idf"]["homeOverlays"] = [entry]
        manifest_dict = {**SAMPLE_MANIFEST, "tools": [{"use": "esp-idf"}]}
    with pytest.raises(ManifestInvalid) as exc:
        _compose_manifest(manifest_dict, config_dict=config_dict)
    message = str(exc.value)
    assert f"{label} home overlay {entry!r}" in message
    assert "profile 'claude-dev' home overlay '.cache'" in message
    assert "'home-cache'" in message


def test_the_recovery_pod_composes_with_the_default_profile_overlays() -> None:
    # An env refused for colliding with its own profile's overlays falls to the floor, which
    # composes with the DEFAULT profile: the default's overlays ride, the env's profile's, its
    # manifest's and its toolchains' do not — and the floor composes.
    config_dict = _with_profile(
        _config_with_profile_overlays([".cache", ".qlty"]), "lean-dev", [".lean"]
    )
    config_dict["toolchains"]["esp-idf"]["homeOverlays"] = [".espressif"]
    config = ControllerConfig.model_validate(config_dict)
    composer = PodComposer(config, "kubecoder-prd", fake_secret_catalog(), SAMPLE_DEPLOYMENT_ID)
    refused = Manifest.model_validate(
        {
            **SAMPLE_MANIFEST,
            "profile": "lean-dev",
            "homeOverlays": [".gradle", "lean"],
            "tools": [{"use": "esp-idf"}],
        }
    )
    repo = "pvginkel/DesignAssistant"
    with pytest.raises(ManifestInvalid, match="profile 'lean-dev' home overlay '.lean'"):
        composer.compose(
            ENV_ID,
            repo,
            refused,
            "tok",
            f"{ENV_ID}.self-tok",
            "checksum-key",
            None,
            catalog_names=composer.catalog_names(),
        )
    composed = composer.compose_recovery(
        ENV_ID, repo, "tok", f"{ENV_ID}.self-tok", "checksum-key", None
    )
    expected = [*_SYSTEM_OVERLAYS, ".cache", ".qlty"]
    assert _persistent_volumes(composed) == [f"home-{d.lstrip('.')}" for d in expected]
    assert persistent_overlay_dirs(recovery_manifest(repo), config) == expected


def test_kube_dir_is_a_per_pod_emptydir() -> None:
    # slice 127 (#397): ~/.kube is the per-pod emptyDir overlay `home-kube` — NOT a hostPath and
    # NOT the shared home — so nothing an earlier pod or an earlier grant left there is visible,
    # and the dir is writable by the env uid under the pod's fsGroup (kubectl's discovery cache).
    # The rest of the overlay tiers are unchanged: the profile's .cache stays per-env persistent,
    # .local the ImageVolume.
    composed = _compose()
    vols = _vols(composed)
    assert vols["home-kube"] == {"name": "home-kube", "emptyDir": {}}
    assert _dev_mounts(composed)["home-kube"] == "/home/ubuntu/.kube"
    assert vols["home-cache"]["hostPath"]["path"] == f"/zpool-dev/{ENV_REL}/home/.cache"
    assert "image" in vols["home-local"]


def test_kube_overlay_is_not_provisioned_on_the_host() -> None:
    # slice 127 (#397): being per-pod is the whole point — `.kube` must not join the per-env
    # persistent tier, so no hostPath volume and no <env_root>/home/.kube dir for storage to
    # provision, and nothing under it can survive a restart or reach the fleet-shared home.
    composed = _compose()
    assert ".kube" not in persistent_overlay_dirs(
        Manifest.model_validate(SAMPLE_MANIFEST), ControllerConfig.model_validate(SAMPLE_CONFIG)
    )
    assert "hostPath" not in _vols(composed)["home-kube"]


def test_vscode_cli_data_is_per_env_persistent_hostpath() -> None:
    # slice 105 / D088 (the original complaint's fix): .vscode-cli-data is a per-env persistent
    # hostPath at <env_root>/home/.vscode-cli-data — so its code_tunnel.json tunnel identity
    # survives the pod — NOT a per-pod emptyDir and NOT the shared home (/zpool-dev/system/home).
    # Exactly one such volume: dropping it from the per-pod emptyDir loop AND adding it to the
    # persistent list must not double-emit it (a duplicate volume name is an invalid pod).
    composed = _compose()
    vscode = [v for v in composed.pod["spec"]["volumes"] if v["name"] == "home-vscode-cli-data"]
    assert len(vscode) == 1
    assert "emptyDir" not in vscode[0]
    assert vscode[0]["hostPath"]["path"] == f"/zpool-dev/{ENV_REL}/home/.vscode-cli-data"
    assert vscode[0]["hostPath"]["type"] == "DirectoryOrCreate"
    # mounted at $HOME/.vscode-cli-data on the dev container (where VSCODE_CLI_DATA_DIR points)
    assert _dev_mounts(composed)["home-vscode-cli-data"] == "/home/ubuntu/.vscode-cli-data"


def test_vscode_cli_data_distinct_hostpath_per_env() -> None:
    # slice 105 / D088 (correctness crux): two different env-ids resolve .vscode-cli-data to
    # DISTINCT per-env hostPaths (rooted at each env's env_root, never the shared home), so two
    # concurrent envs keep distinct tunnel identities.
    config = ControllerConfig.model_validate(SAMPLE_CONFIG)
    manifest = Manifest.model_validate(SAMPLE_MANIFEST)
    composer = PodComposer(config, "kubecoder-prd", fake_secret_catalog(), SAMPLE_DEPLOYMENT_ID)

    def _vscode_path(env_id: str, repo: str) -> str:
        pod = composer.compose(
            env_id,
            repo,
            manifest,
            "tok",
            f"{env_id}.self-tok",
            "checksum-key",
            None,
            catalog_names=composer.catalog_names(),
        ).pod
        vols = {v["name"]: v for v in pod["spec"]["volumes"]}
        return vols["home-vscode-cli-data"]["hostPath"]["path"]

    a = _vscode_path("pvginkel-alpha-aaa111", "pvginkel/Alpha")
    b = _vscode_path("pvginkel-beta-bbb222", "pvginkel/Beta")
    assert a == "/zpool-dev/pvginkel-alpha/envs/aaa111/home/.vscode-cli-data"
    assert b == "/zpool-dev/pvginkel-beta/envs/bbb222/home/.vscode-cli-data"
    assert a != b


def test_shared_tier_not_overlaid() -> None:
    # TS-01-06: the shared-tier dirs (.claude, .claude.json, .vscode-cli-shared, the dotfiles) are
    # NOT overlay volumes; the shared home hostPath + the .local ImageVolume are unchanged.
    composed = _compose()
    vols = _vols(composed)
    for shared in ("home-claude", "home-claude.json", "home-vscode-cli-shared"):
        assert shared not in vols
    assert vols["home"]["hostPath"]["path"] == "/zpool-dev/system/home"
    assert vols["home-local"]["image"]["reference"] == (
        "registry:5000/kube-coder-dev-local-home:latest"
    )


def test_persistent_overlay_backing_path_stable() -> None:
    # TS-01-07 (CT-07): two compositions of the same env_id (two pod generations) resolve a given
    # persistent overlay to the IDENTICAL <zfsHost>/<env-id>/home/<dir> path — restart-survival by
    # construction.
    first = _compose()
    second = _compose()
    p1 = {v["name"]: v for v in first.pod["spec"]["volumes"]}["home-cache"]
    p2 = {v["name"]: v for v in second.pod["spec"]["volumes"]}["home-cache"]
    assert p1["hostPath"]["path"] == p2["hostPath"]["path"] == f"/zpool-dev/{ENV_REL}/home/.cache"


def test_vscode_cli_servers_persistent_and_writable() -> None:
    # RE-01: the worker's RetainServer symlink target ~/.vscode-cli-servers is present as a per-env
    # persistent overlay at the same in-container path — backed by durable host storage, not the
    # shared home (no worker change needed).
    composed = _compose()
    vols = _vols(composed)
    mounts = _dev_mounts(composed)
    assert vols["home-vscode-cli-servers"]["hostPath"]["path"] == (
        f"/zpool-dev/{ENV_REL}/home/.vscode-cli-servers"
    )
    assert mounts["home-vscode-cli-servers"] == "/home/ubuntu/.vscode-cli-servers"


# --- home_overlays admission guards (D096; TS-02) --------------------------------------


@pytest.mark.parametrize("dirname", [".npm", ".npm-global"])
def test_npm_dirs_are_ordinary_declarable_overlays(dirname: str) -> None:
    # CT-02 (slice 116, flip of TS-POD-14): .npm/.npm-global left the system list, so declaring
    # one is a FIRST-CLASS manifest overlay (no longer a verbatim-system dedup) — accepted,
    # exactly one per-env hostPath volume + one mount at $HOME/<dir>, no ManifestInvalid.
    composed = _compose_manifest({**SAMPLE_MANIFEST, "homeOverlays": [dirname]})
    vol_name = f"home-{dirname.lstrip('.')}"
    npm_vols = [v for v in composed.pod["spec"]["volumes"] if v["name"] == vol_name]
    assert len(npm_vols) == 1
    assert npm_vols[0]["hostPath"]["path"] == f"/zpool-dev/{ENV_REL}/home/{dirname}"
    dev = composed.pod["spec"]["containers"][0]
    npm_mounts = [m for m in dev["volumeMounts"] if m["name"] == vol_name]
    assert len(npm_mounts) == 1
    assert npm_mounts[0]["mountPath"] == f"/home/ubuntu/{dirname}"


def test_npm_global_alternate_dotting_no_longer_collides() -> None:
    # The semantic inversion of the reclaim (slice 116): with .npm-global out of the system list,
    # 'npm-global' derives home-npm-global, which collides with nothing — flipped from REJECTED
    # (the old alternate-dotting bypass) to a valid ordinary overlay.
    composed = _compose_manifest({**SAMPLE_MANIFEST, "homeOverlays": ["npm-global"]})
    vols = [v for v in composed.pod["spec"]["volumes"] if v["name"] == "home-npm-global"]
    assert len(vols) == 1
    assert vols[0]["hostPath"]["path"] == f"/zpool-dev/{ENV_REL}/home/npm-global"


def test_reject_home_overlay_cross_tier_local() -> None:
    # TS-02-02 (GUARD-Q1): .local (the ImageVolume tier) is rejected — it is not a verbatim
    # system-list dir, so it collides with a built-in tier. (.vscode-cli-data is NO LONGER here: it
    # is now a verbatim system-list member and thus a legitimate dedup — slice 105 / D088.)
    with pytest.raises(ManifestInvalid) as exc:
        _compose_manifest({**SAMPLE_MANIFEST, "homeOverlays": [".local"]})
    assert ".local" in str(exc.value)


@pytest.mark.parametrize("entry", [".kube", "kube", "..kube"])
def test_reject_home_overlay_cross_tier_kube(entry: str) -> None:
    # slice 127 (#397): .kube is the per-pod emptyDir tier, NOT a system-list dir, so a manifest or
    # toolchain entry deriving home-kube is refused at admission whatever its dotting — composing
    # it would put two volumes at $HOME/.kube and duplicate the volume name (an invalid pod).
    with pytest.raises(ManifestInvalid) as exc:
        _compose_manifest({**SAMPLE_MANIFEST, "homeOverlays": [entry]})
    assert entry in str(exc.value)
    assert "home-kube" in str(exc.value)


def test_accept_vscode_cli_data_home_overlay_dedup() -> None:
    # slice 105 / D088 (flip of the old TS-02-02): .vscode-cli-data is now a verbatim system-list
    # member, so a manifest homeOverlays: ['.vscode-cli-data'] is a legitimate dedup — accepted,
    # exactly one home-vscode-cli-data hostPath volume + one mount, no ManifestInvalid.
    composed = _compose_manifest({**SAMPLE_MANIFEST, "homeOverlays": [".vscode-cli-data"]})
    vscode_vols = [
        v for v in composed.pod["spec"]["volumes"] if v["name"] == "home-vscode-cli-data"
    ]
    assert len(vscode_vols) == 1
    assert vscode_vols[0]["hostPath"]["path"] == f"/zpool-dev/{ENV_REL}/home/.vscode-cli-data"
    dev = composed.pod["spec"]["containers"][0]
    assert len([m for m in dev["volumeMounts"] if m["name"] == "home-vscode-cli-data"]) == 1


@pytest.mark.parametrize(
    "entry",
    [".Foo", "...", ".foo_bar", "x-", "." + "a" * 60],  # last: home-<60a> = 65 chars > 63
)
def test_reject_home_overlay_dns1123_unsafe(entry: str) -> None:
    # TS-02-03 (GUARD-Q2): an entry that PASSES the contract validator but derives an invalid
    # DNS-1123 volume name is rejected, naming the entry + the derived name. The length bound is
    # on the DERIVED vol ('home-' + body), not the raw entry.
    with pytest.raises(ManifestInvalid) as exc:
        _compose_manifest({**SAMPLE_MANIFEST, "homeOverlays": [entry]})
    msg = str(exc.value)
    assert entry in msg
    assert f"home-{entry.lstrip('.')}" in msg


def test_accept_ordinary_home_overlays() -> None:
    # TS-02-04: ordinary names compose cleanly as persistent hostPath overlays (home-gradle/
    # home-nuget/home-cargo/home-m2).
    composed = _compose_manifest(
        {**SAMPLE_MANIFEST, "homeOverlays": [".gradle", ".nuget", ".cargo", ".m2"]}
    )
    vols = _vols(composed)
    for vol in ("home-gradle", "home-nuget", "home-cargo", "home-m2"):
        assert "hostPath" in vols[vol]


def test_validate_home_overlays_pure() -> None:
    # TS-POD-16 (F2): validate_home_overlays is callable directly (no composer instance) — raises
    # for a cross-tier and a DNS-unsafe entry, returns None for a clean manifest, so it can run in
    # _bring_up before ensure_env. The reserved example is a STILL-reserved dir (.local, the
    # ImageVolume tier — NOT .vscode-cli-data, now an accepted verbatim-system dedup).
    # Signature is (manifest, config) — slice 054.
    config = ControllerConfig.model_validate(SAMPLE_CONFIG)
    bad_cross = Manifest.model_validate({**SAMPLE_MANIFEST, "homeOverlays": [".local"]})
    bad_dns = Manifest.model_validate({**SAMPLE_MANIFEST, "homeOverlays": ["..."]})
    clean = Manifest.model_validate({**SAMPLE_MANIFEST, "homeOverlays": [".gradle"]})
    with pytest.raises(ManifestInvalid):
        validate_home_overlays(bad_cross, config)
    with pytest.raises(ManifestInvalid):
        validate_home_overlays(bad_dns, config)
    assert validate_home_overlays(clean, config) is None


# --- M1: derived-volume-name collision closes the alternate-dotting bypass (TS-02-07) ---


@pytest.mark.parametrize(
    "entry",
    [
        "cache",  # home-cache collides with the profile's .cache volume
        "local",  # home-local collides with the .local ImageVolume
        "..cache",  # lstrips to home-cache — same collision via different dotting
        "vscode-server",  # home-vscode-server collides with the system-list .vscode-server
    ],
)
def test_reject_home_overlay_alternate_dotting_collision_pure(entry: str) -> None:
    # M1 (GUARD-Q1): a contract-valid entry whose DERIVED volume name collides with a built-in
    # tier or a profile entry — even though the AUTHORED string differs from the other's authored
    # dir — is rejected by the pure validator (it would otherwise emit a pod with duplicate volume
    # names).
    config = ControllerConfig.model_validate(SAMPLE_CONFIG)
    manifest = Manifest.model_validate({**SAMPLE_MANIFEST, "homeOverlays": [entry]})
    with pytest.raises(ManifestInvalid) as exc:
        validate_home_overlays(manifest, config)
    msg = str(exc.value)
    assert entry in msg
    assert f"home-{entry.lstrip('.')}" in msg  # the derived volume name is named


@pytest.mark.parametrize("entry", ["cache", "local", "..cache", "vscode-server"])
def test_reject_home_overlay_alternate_dotting_collision_compose(entry: str) -> None:
    # M1: the same bypass cases are rejected on the compose/create path (restart 422 / create
    # error), not just via the pure validator.
    with pytest.raises(ManifestInvalid):
        _compose_manifest({**SAMPLE_MANIFEST, "homeOverlays": [entry]})


def test_reject_home_overlay_manifest_internal_derived_dup() -> None:
    # M1: two manifest entries that derive the SAME volume name via DIFFERENT dotting (.gradle +
    # gradle → home-gradle) cannot coexist — rejected, naming both entries' shared derived volume.
    with pytest.raises(ManifestInvalid) as exc:
        _compose_manifest({**SAMPLE_MANIFEST, "homeOverlays": [".gradle", "gradle"]})
    msg = str(exc.value)
    assert "home-gradle" in msg


def test_accept_home_overlay_manifest_internal_exact_repeat() -> None:
    # TS-POD-18 (the 5.3 relaxation): an EXACT-dirname repeat within the manifest ([.gradle,
    # .gradle]) is a dedup, NOT a collision — coherent with persistent_overlay_dirs which already
    # dedups it. Composes to exactly one home-gradle volume/mount.
    composed = _compose_manifest({**SAMPLE_MANIFEST, "homeOverlays": [".gradle", ".gradle"]})
    gradle_vols = [v for v in composed.pod["spec"]["volumes"] if v["name"] == "home-gradle"]
    assert len(gradle_vols) == 1
    dev = composed.pod["spec"]["containers"][0]
    assert len([m for m in dev["volumeMounts"] if m["name"] == "home-gradle"]) == 1


def test_verbatim_system_overlay_dedups_not_rejected() -> None:
    # M1 (CT-01): a VERBATIM system-list entry (.vscode-server) is a legitimate dedup — it does NOT
    # trip the built-in-collision guard, and composes to exactly one .vscode-server volume/mount.
    composed = _compose_manifest({**SAMPLE_MANIFEST, "homeOverlays": [".vscode-server"]})
    vols = [v for v in composed.pod["spec"]["volumes"] if v["name"] == "home-vscode-server"]
    assert len(vols) == 1
    dev = composed.pod["spec"]["containers"][0]
    assert len([m for m in dev["volumeMounts"] if m["name"] == "home-vscode-server"]) == 1


def test_no_seed_repo_init() -> None:
    # Per D045 the controller clones; the env pod has no seed-repo init container.
    pod = _compose().pod
    assert "seed-repo" not in {c["name"] for c in pod["spec"]["initContainers"]}


def test_no_ports_yields_no_service() -> None:
    # A bare env (default manifest: no app ports, no exposed service ports) gets no Service —
    # a LoadBalancer with an empty spec.ports is rejected by the API server.
    config = ControllerConfig.model_validate(SAMPLE_CONFIG)
    manifest = Manifest.model_validate({"cwd": "Animals", "capabilities": {"github": "rw"}})
    composer = PodComposer(config, "kubecoder-prd", fake_secret_catalog(), SAMPLE_DEPLOYMENT_ID)
    composed = composer.compose(
        ENV_ID,
        "pvginkel/Animals",
        manifest,
        "tok",
        f"{ENV_ID}.self-tok",
        "checksum-key",
        None,
        catalog_names=composer.catalog_names(),
    )
    assert composed.service is None


def test_github_none_omits_gh_token() -> None:
    config = ControllerConfig.model_validate(SAMPLE_CONFIG)
    manifest = Manifest.model_validate({**SAMPLE_MANIFEST, "capabilities": {"github": "none"}})
    composer = PodComposer(config, "kubecoder-prd", fake_secret_catalog(), SAMPLE_DEPLOYMENT_ID)
    pod = composer.compose(
        ENV_ID,
        "pvginkel/DA",
        manifest,
        "tok",
        f"{ENV_ID}.self-tok",
        "checksum-key",
        None,
        catalog_names=composer.catalog_names(),
    ).pod
    env_names = {e["name"] for e in pod["spec"]["containers"][0]["env"]}
    assert "GH_TOKEN" not in env_names


# --- tool sidecars (D078) + tool-container parity (slice 055, D117) ---------------------


# The dev-container-exclusive base mounts a tool sidecar never carries. run-kubecoder left this
# set in slice 119: tool-parity sidecars now mount it (read-only), so it is no longer dev-only.
# The worker ImageVolume left it in slice 125: every tool sidecar mounts it, because the exec
# daemon it runs as its container command comes from there. env-config left it in slice 169: every
# tool sidecar mounts it, so a cexec issued inside one can read the activation map. The vsix
# ImageVolume JOINED it in slice 104: only the dev container runs the VS Code tunnel that installs
# the extension.
_DEV_ONLY_MOUNTS = {"state", "etc-claude-code", VSIX_VOLUME_NAME}
# The base mounts no NON-parity sidecar (samba, the image builder) carries: the dev-only set plus
# env-config, which only the dev container and the tool-parity sidecars mount.
_NON_PARITY_SIDECAR_MOUNTS = _DEV_ONLY_MOUNTS | {"env-config"}
# The base mounts excluded from the byte-equality home-stack parity subset (_home_stack): the
# non-parity sidecar set (env-config is a parity mount but not part of the home stack — asserted
# on its own), the worker ImageVolume (a binary delivery, not part of the home stack — likewise),
# and run-kubecoder, which BOTH roles mount but with different specs — writable
# {name, mountPath} on dev, read-only {name, mountPath, readOnly} on the sidecar — so it can
# never join a byte-identical comparison. Doubles as the isolation set the samba sidecar asserts
# disjoint from.
_NON_PARITY_BASE_MOUNTS = _NON_PARITY_SIDECAR_MOUNTS | {"run-kubecoder", WORKER_VOLUME_NAME}
_SHARED_RUNTIME_MOUNTS = {SHARED_TMP_VOLUME, RUN_USER_VOLUME}


def _sidecar(composed, name: str) -> dict:
    return {c["name"]: c for c in composed.pod["spec"]["initContainers"]}[name]


def _mounts_map(container) -> dict[str, str]:
    return {m["name"]: m["mountPath"] for m in container["volumeMounts"]}


def _home_stack(container) -> dict[str, dict]:
    """The shared home-stack + kubeconfig portion of a container's mounts (name -> the full mount
    spec minus its name) — i.e. everything except work, _NON_PARITY_BASE_MOUNTS (whose own comment
    states why each entry is out), the shared-runtime mounts, and any /dev/shm mount. This is the
    D117 parity subset that must be byte-identical between the dev container and every tool
    sidecar."""
    out: dict[str, dict] = {}
    for m in container["volumeMounts"]:
        name = m["name"]
        if (
            name == "work"
            or name in _NON_PARITY_BASE_MOUNTS
            or name in _SHARED_RUNTIME_MOUNTS
            or name.startswith("shm-")
        ):
            continue
        out[name] = {k: v for k, v in m.items() if k != "name"}
    return out


def _platform_block(tool_name: str) -> list[dict]:
    """The controller-projected tool-sidecar env (slice 088): the parity HOME plus the
    seven-member KUBECODER_* platform block, every member unconditional. Fixed literals — never
    derived from composer output — so a member drifting out of the block fails here."""
    secret = f"{ENV_ID}-control"
    return [
        {"name": "HOME", "value": "/home/ubuntu"},
        {"name": "KUBECODER_ENVIRONMENT_ID", "value": ENV_ID},
        {"name": "KUBECODER_CONTROL_PORT", "value": "44555"},
        {"name": "KUBECODER_WORK_ROOT", "value": "/work"},
        {"name": "KUBECODER_TOOL_NAME", "value": tool_name},
        {
            "name": "KUBECODER_CONTROL_TOKEN",
            "valueFrom": {"secretKeyRef": {"name": secret, "key": "controlToken"}},
        },
        {
            "name": "KUBECODER_ENV_TOKEN",
            "valueFrom": {"secretKeyRef": {"name": secret, "key": "selfActionToken"}},
        },
        {
            "name": "KUBECODER_CONTROLLER_URL",
            "value": "http://kubecoder-controller.kubecoder-prd.svc.cluster.local:8080",
        },
    ]


def test_tool_sidecar_native_and_named() -> None:
    # CT-01/CT-03: a declared tool yields a native sidecar named exactly the tool name, carrying its
    # declared image/workingDir/resources + the composed exec-daemon command (slice 125 — no
    # keep-alive, no tty, no args), and its env now carries the authoritative HOME + platform block
    # MERGED with the declared env (block first, IDF_TARGET preserved — TS-02-01, slice 088).
    tool = {
        "name": "esp-idf",
        "image": "registry:5000/esp-idf:latest",
        "workingDir": "/work/firmware",
        "env": [{"name": "IDF_TARGET", "value": "esp32"}],
        "resources": {"limits": {"memory": "2Gi"}},
    }
    pod = _compose_manifest({**SAMPLE_MANIFEST, "tools": [tool]}).pod
    inits = {c["name"]: c for c in pod["spec"]["initContainers"]}
    assert "esp-idf" in inits
    sidecar = inits["esp-idf"]
    assert sidecar["restartPolicy"] == "Always"  # native sidecar
    assert sidecar["image"] == "registry:5000/esp-idf:latest"
    assert sidecar["command"] == [EXEC_DAEMON_BINARY, "/run/user/1000/cexec-esp-idf.sock"]
    assert "args" not in sidecar and "tty" not in sidecar  # the keep-alive surface is gone
    assert sidecar["workingDir"] == "/work/firmware"
    assert sidecar["env"] == [
        *_platform_block("esp-idf"),
        {"name": "IDF_TARGET", "value": "esp32"},
    ]
    # The declared limit passes through; the memory request is booked at 0 by composition (D124).
    assert sidecar["resources"] == {
        "limits": {"memory": "2Gi"},
        "requests": {"memory": "0"},
    }


def test_tool_sidecar_omits_workingdir_but_env_always_has_platform_block() -> None:
    # TS-07-03: the minimal tool (no workingDir, no declared env) still omits workingDir, but env is
    # now ALWAYS present — the authoritative parity HOME + the platform block (D117, slice 088).
    pod = _compose_manifest({**SAMPLE_MANIFEST, "tools": [_TOOL]}).pod
    sidecar = {c["name"]: c for c in pod["spec"]["initContainers"]}["esp-idf"]
    assert "workingDir" not in sidecar
    assert sidecar["env"] == _platform_block("esp-idf")


def test_tool_sidecar_mounts_full_parity_stack() -> None:
    # CT-02/CT-04/CT-05: the tool now mounts the FULL tool-container parity stack — work + the dev
    # container's home stack (home base, .local ImageVolume, the persistent overlays incl.
    # .vscode-cli-data and the profile's .cache, the base kubeconfig) + the shared /tmp +
    # /run/user/<uid> — and carries no
    # per-container runAsUser (it inherits the pod-level securityContext = env uid).
    pod = _compose_manifest({**SAMPLE_MANIFEST, "tools": [_TOOL]}).pod
    sidecar = {c["name"]: c for c in pod["spec"]["initContainers"]}["esp-idf"]
    mounts = _mounts_map(sidecar)
    assert mounts["work"] == "/work"
    assert mounts["run-kubecoder"] == "/run/kubecoder"  # read-only, slice 119
    assert mounts["home"] == "/home/ubuntu"
    assert mounts["home-local"] == "/home/ubuntu/.local"  # CT-05: .local reversed into tools
    # slice 127: the per-pod .kube emptyDir too, so a cexec into the sidecar shows the SAME
    # kubeconfig file set as the dev container rather than the shared home underneath.
    assert mounts["home-kube"] == "/home/ubuntu/.kube"
    assert mounts["home-vscode-cli-data"] == "/home/ubuntu/.vscode-cli-data"
    assert mounts["home-cache"] == "/home/ubuntu/.cache"
    assert mounts["kubeconfig"] == "/home/ubuntu/.kube/config"
    assert mounts[SHARED_TMP_VOLUME] == "/tmp"
    assert mounts[RUN_USER_VOLUME] == "/run/user/1000"
    assert "securityContext" not in sidecar  # no per-container runAsUser


def test_tool_sidecar_home_stack_equals_dev_container() -> None:
    # TS-01-02: every tool sidecar (inline AND toolchain) mounts the IDENTICAL home stack at the
    # IDENTICAL paths/subPaths as the dev container — parity by construction (one shared helper).
    composed = _compose_manifest({**SAMPLE_MANIFEST, "tools": [_TOOL_RENAMED, {"use": "esp-idf"}]})
    dev = composed.pod["spec"]["containers"][0]
    dev_stack = _home_stack(dev)
    inline = _home_stack(_sidecar(composed, "esp-idf-tool"))
    toolchain = _home_stack(_sidecar(composed, "esp-idf"))
    # The toolchain's own .espressif persistent overlay is in the dev container's stack too (it is a
    # per-env persistent overlay unioned in), so all three stacks are equal.
    assert inline == toolchain == dev_stack
    assert dev_stack["home-espressif"]["mountPath"] == "/home/ubuntu/.espressif"


def test_run_kubecoder_read_only_on_inline_and_toolchain_sidecars() -> None:
    # slice 119 (#295): BOTH parity sidecar flavors — inline tool (D078) and catalog toolchain
    # (D115) — mount the worker-written run-kubecoder emptyDir read-only at /run/kubecoder with
    # no subPath, so /run/kubecoder/env-name is readable in-tool while the dev container's
    # worker stays the sole writer.
    composed = _compose_manifest({**SAMPLE_MANIFEST, "tools": [_TOOL_RENAMED, {"use": "esp-idf"}]})
    for name in ("esp-idf-tool", "esp-idf"):
        mount = next(
            m for m in _sidecar(composed, name)["volumeMounts"] if m["name"] == "run-kubecoder"
        )
        assert mount == {
            "name": "run-kubecoder",
            "mountPath": "/run/kubecoder",
            "readOnly": True,
        }


def test_env_config_on_inline_and_toolchain_sidecars() -> None:
    # slice 169 (R1): BOTH parity sidecar flavors — inline tool (D078) and catalog toolchain
    # (D115) — mount env-config with the SAME spec the dev container carries, so
    # tool-activation.json and env.json resolve at the /etc/kubecoder paths the worker falls back
    # to when the pointer vars are unset. Without the activation map a cexec issued inside a
    # sidecar cannot resolve a target at all.
    composed = _compose_manifest({**SAMPLE_MANIFEST, "tools": [_TOOL_RENAMED, {"use": "esp-idf"}]})
    dev = composed.pod["spec"]["containers"][0]
    expected = next(m for m in dev["volumeMounts"] if m["name"] == "env-config")
    assert expected == {"name": "env-config", "mountPath": "/etc/kubecoder"}
    for name in ("esp-idf-tool", "esp-idf"):
        mounts = [m for m in _sidecar(composed, name)["volumeMounts"] if m["name"] == "env-config"]
        assert mounts == [expected], name


def test_tool_sidecar_excludes_dev_only_mounts() -> None:
    # TS-01 (invert of the old no-overlays assertion): the tool DOES mount the home overlays +
    # .local now (and, since slice 119, run-kubecoder read-only; since slice 125, the worker
    # ImageVolume; since slice 169, env-config), and only the genuinely dev-container-exclusive
    # mounts (state, /etc/claude-code, and — since slice 104 — the vsix ImageVolume) remain absent
    # from the sidecar.
    pod = _compose_manifest({**SAMPLE_MANIFEST, "tools": [_TOOL]}).pod
    sidecar = {c["name"]: c for c in pod["spec"]["initContainers"]}["esp-idf"]
    mount_names = {m["name"] for m in sidecar["volumeMounts"]}
    # the overlays + .local ARE present now
    assert {"home", "home-local", "home-cache", "home-vscode-cli-data"} <= mount_names
    assert "run-kubecoder" in mount_names  # read-only since slice 119, asserted in its own test
    assert WORKER_VOLUME_NAME in mount_names  # the exec daemon's own volume, slice 125
    assert "env-config" in mount_names  # the activation channel, slice 169, asserted on its own
    # the dev-only mounts are NOT
    assert mount_names.isdisjoint(_DEV_ONLY_MOUNTS)


def test_tool_sidecar_home_declares_wins_over_author_home() -> None:
    # TS-02-03: an inline tool whose author env sets HOME=/somewhere-else does NOT win — the
    # controller's authoritative HOME=/home/ubuntu is emitted, with no duplicate HOME entry.
    tool = {
        **_TOOL,
        "env": [{"name": "HOME", "value": "/somewhere-else"}, {"name": "K", "value": "v"}],
    }
    pod = _compose_manifest({**SAMPLE_MANIFEST, "tools": [tool]}).pod
    sidecar = {c["name"]: c for c in pod["spec"]["initContainers"]}["esp-idf"]
    homes = [e for e in sidecar["env"] if e["name"] == "HOME"]
    assert homes == [{"name": "HOME", "value": "/home/ubuntu"}]  # exactly one, controller's value
    assert {"name": "K", "value": "v"} in sidecar["env"]  # the other author var survives


# --- toolchain selectors (slice 054, D115) + parity (slice 055, D117) ------------------


def _toolchain_inits(composed) -> dict[str, dict]:
    return {c["name"]: c for c in composed.pod["spec"]["initContainers"]}


def test_toolchain_sidecar_native_and_named() -> None:
    # TS-POD-01 (CT-03): a {use: esp-idf} selector composes a native sidecar named by the CATALOG
    # name, with image/resources from the raw container dict, restartPolicy Always, and the full
    # parity stack (work + home stack + shared /tmp + /run/user). The command is the composer's own
    # exec daemon (slice 125) — the catalog cannot declare one. Env carries the authoritative parity
    # HOME + the platform block (slice 088).
    composed = _compose_manifest({**SAMPLE_MANIFEST, "tools": [{"use": "esp-idf"}]})
    inits = _toolchain_inits(composed)
    assert "esp-idf" in inits
    sidecar = inits["esp-idf"]
    assert sidecar["restartPolicy"] == "Always"
    assert sidecar["image"] == "registry:5000/esp-idf:latest"
    assert sidecar["command"] == [EXEC_DAEMON_BINARY, "/run/user/1000/cexec-esp-idf.sock"]
    assert "tty" not in sidecar and "args" not in sidecar
    # The catalog limit passes through; the memory request is booked at 0 by composition (D124).
    assert sidecar["resources"] == {
        "limits": {"memory": "2Gi"},
        "requests": {"memory": "0"},
    }
    mounts = _mounts_map(sidecar)
    assert mounts["work"] == "/work"
    assert mounts["home"] == "/home/ubuntu"
    assert mounts[SHARED_TMP_VOLUME] == "/tmp"
    assert mounts[RUN_USER_VOLUME] == "/run/user/1000"
    assert sidecar["env"] == _platform_block("esp-idf")  # TS-02-02, slice 088
    assert "securityContext" not in sidecar  # inherits the pod-level uid


def test_toolchain_selector_resources_overlay_catalog_key_by_key() -> None:
    # KC-120: a selector's `resources` is laid over the catalog container's — limits.memory is the
    # selector's, a catalog cpu limit the selector leaves out survives, an explicit request rides
    # through — and the catalog's own block is left untouched for every other env.
    config_dict = copy.deepcopy(SAMPLE_CONFIG)
    config_dict["toolchains"]["esp-idf"]["container"]["resources"] = {
        "limits": {"memory": "2Gi", "cpu": "4"}
    }
    selector = {
        "use": "esp-idf",
        "resources": {"limits": {"memory": "8Gi"}, "requests": {"cpu": "1"}},
    }
    composed = _compose_manifest({**SAMPLE_MANIFEST, "tools": [selector]}, config_dict=config_dict)
    assert _toolchain_inits(composed)["esp-idf"]["resources"] == {
        "limits": {"memory": "8Gi", "cpu": "4"},
        "requests": {"cpu": "1", "memory": "0"},
    }
    plain = _compose_manifest(
        {**SAMPLE_MANIFEST, "tools": [{"use": "esp-idf"}]}, config_dict=config_dict
    )
    assert _toolchain_inits(plain)["esp-idf"]["resources"] == {
        "limits": {"memory": "2Gi", "cpu": "4"},
        "requests": {"memory": "0"},
    }


def test_toolchain_selector_resources_may_lower_the_catalog_limit() -> None:
    # KC-120: the override is unbounded, like an inline tool's — lowering is allowed too.
    selector = {"use": "esp-idf", "resources": {"limits": {"memory": "512Mi"}}}
    composed = _compose_manifest({**SAMPLE_MANIFEST, "tools": [selector]})
    assert _toolchain_inits(composed)["esp-idf"]["resources"]["limits"] == {"memory": "512Mi"}


def test_service_selector_resources_overlay_catalog_key_by_key() -> None:
    # Slice 252: a service selector's `resources` is laid over the catalog container's as a
    # toolchain selector's is — limits.memory is the selector's, a catalog cpu limit the selector
    # leaves out survives, a limits-only memory books a 0 request (D124) beside an explicit cpu one.
    config_dict = copy.deepcopy(SAMPLE_CONFIG)
    config_dict["services"]["postgres"]["container"]["resources"] = {
        "limits": {"memory": "1Gi", "cpu": "2"}
    }
    selector = {
        "use": "postgres",
        "resources": {"limits": {"memory": "4Gi"}, "requests": {"cpu": "1"}},
    }
    composed = _compose_manifest(
        {**SAMPLE_MANIFEST, "services": [selector]}, config_dict=config_dict
    )
    assert _sidecar(composed, "postgres")["resources"] == {
        "limits": {"memory": "4Gi", "cpu": "2"},
        "requests": {"cpu": "1", "memory": "0"},
    }


def test_service_selector_resources_explicit_memory_request_rides_through() -> None:
    # Slice 252: an override's explicit requests.memory reaches the pod spec as written (D124).
    selector = {
        "use": "postgres",
        "resources": {"limits": {"memory": "2Gi"}, "requests": {"memory": "1Gi"}},
    }
    composed = _compose_manifest({**SAMPLE_MANIFEST, "services": [selector]})
    assert _sidecar(composed, "postgres")["resources"] == {
        "limits": {"memory": "2Gi"},
        "requests": {"memory": "1Gi"},
    }


def test_service_selector_resources_may_lower_the_catalog_limit() -> None:
    # Slice 252: the override is unbounded, like a toolchain selector's — lowering is allowed too.
    selector = {"use": "postgres", "resources": {"limits": {"memory": "256Mi"}}}
    composed = _compose_manifest({**SAMPLE_MANIFEST, "services": [selector]})
    assert _sidecar(composed, "postgres")["resources"] == {
        "limits": {"memory": "256Mi"},
        "requests": {"memory": "0"},
    }


def test_service_selector_resources_leave_the_shared_catalog_block_untouched() -> None:
    # Slice 252 (D029): one composer composes every env from one catalog, so an env's override is
    # laid into new dicts — the next env selecting the same service, with no override, composes
    # under the catalog's resources.
    config = ControllerConfig.model_validate(SAMPLE_CONFIG)
    composer = PodComposer(config, "kubecoder-prd", fake_secret_catalog(), SAMPLE_DEPLOYMENT_ID)

    def postgres_resources(services: list) -> dict:
        composed = composer.compose(
            ENV_ID,
            "pvginkel/DesignAssistant",
            Manifest.model_validate({**SAMPLE_MANIFEST, "services": services}),
            "control-tok",
            f"{ENV_ID}.self-tok",
            "checksum-key",
            None,
            catalog_names=composer.catalog_names(),
        )
        return _sidecar(composed, "postgres")["resources"]

    override = {"limits": {"memory": "4Gi"}, "requests": {"memory": "2Gi"}}
    assert postgres_resources([{"use": "postgres", "resources": override}]) == override
    assert postgres_resources(["postgres"]) == {
        "limits": {"memory": "1Gi"},
        "requests": {"memory": "0"},
    }
    assert config.services["postgres"].container["resources"] == {"limits": {"memory": "1Gi"}}


def test_service_selector_resources_change_nothing_but_that_sidecars_resources() -> None:
    # Slice 252: the override reaches the service's sidecar alone — the env's other containers,
    # its volumes and its Services compose exactly as without it. Slice 253: its env file states
    # that service's limit, and is otherwise as without it.
    override = {"limits": {"memory": "2Gi"}}
    services = [{"use": "minio", "expose": [9000], "resources": override}, "postgres"]
    plain = _compose_manifest(SAMPLE_MANIFEST)
    composed = _compose_manifest({**SAMPLE_MANIFEST, "services": services})
    assert _sidecar(composed, "minio")["resources"] == {
        "limits": {"memory": "2Gi"},
        "requests": {"memory": "256Mi"},
    }
    _sidecar(composed, "minio")["resources"] = _sidecar(plain, "minio")["resources"]
    config_map, plain_config_map = composed.config_map(None), plain.config_map(None)
    env_file = json.loads(config_map["data"].pop("env.json"))
    plain_env_file = json.loads(plain_config_map["data"].pop("env.json"))
    minio = next(s for s in env_file["services"] if s["name"] == "minio")
    assert minio["memoryLimit"] == "2Gi"
    minio["memoryLimit"] = "512Mi"
    assert env_file == plain_env_file
    assert config_map == plain_config_map
    assert dataclasses.replace(composed, config_map=plain.config_map) == plain


def test_toolchain_and_inline_converge_on_parity_stack() -> None:
    # TS-POD-17 (CT-03/RE-01): the inline-tool sidecar and the toolchain sidecar converge on the
    # SAME mount set (the shared parity helper) — work + the home stack + shared /tmp + /run/user.
    composed = _compose_manifest({**SAMPLE_MANIFEST, "tools": [_TOOL_RENAMED, {"use": "esp-idf"}]})
    inits = _toolchain_inits(composed)
    inline = _mounts_map(inits["esp-idf-tool"])
    toolchain = _mounts_map(inits["esp-idf"])
    assert inline == toolchain
    assert {"work", "home", "home-local", SHARED_TMP_VOLUME, RUN_USER_VOLUME} <= set(inline)


def test_toolchain_sidecar_home_declared_in_raw_env_loses_and_valuefrom_survives() -> None:
    # M1 (TS-02): a toolchain whose raw container.env declares its own HOME does NOT win — the
    # controller's authoritative HOME is emitted (no duplicate). A raw env entry carrying a
    # valueFrom (permitted on the unvalidated toolchain container, unlike an inline tool) is passed
    # through VERBATIM, preserving the valueFrom rather than re-flattening it to name/value.
    config_dict = copy.deepcopy(SAMPLE_CONFIG)
    config_dict["toolchains"]["esp-idf"]["container"]["env"] = [
        {"name": "HOME", "value": "/somewhere-else"},
        {"name": "SECRET", "valueFrom": {"secretKeyRef": {"name": "s", "key": "k"}}},
    ]
    composed = _compose_manifest(
        {**SAMPLE_MANIFEST, "tools": [{"use": "esp-idf"}]}, config_dict=config_dict
    )
    sidecar = _sidecar(composed, "esp-idf")
    homes = [e for e in sidecar["env"] if e["name"] == "HOME"]
    assert homes == [{"name": "HOME", "value": "/home/ubuntu"}]  # controller's wins, once
    # the valueFrom entry survives verbatim (not dropped, not re-flattened)
    assert {
        "name": "SECRET",
        "valueFrom": {"secretKeyRef": {"name": "s", "key": "k"}},
    } in sidecar["env"]


def test_toolchain_raw_declared_volume_mounts_are_prepended() -> None:
    # M4: a toolchain whose raw container declares its own volumeMounts keeps them PREPENDED to the
    # parity stack (today's ordering), and the parity stack still follows.
    config_dict = copy.deepcopy(SAMPLE_CONFIG)
    config_dict["toolchains"]["esp-idf"]["container"]["volumeMounts"] = [
        {"name": "work", "mountPath": "/custom"}
    ]
    composed = _compose_manifest(
        {**SAMPLE_MANIFEST, "tools": [{"use": "esp-idf"}]}, config_dict=config_dict
    )
    sidecar = _sidecar(composed, "esp-idf")
    first = sidecar["volumeMounts"][0]
    assert first == {"name": "work", "mountPath": "/custom"}  # raw-declared mount stays first
    # the parity stack still follows (home + shared runtime present after the prepended mount)
    names = {m["name"] for m in sidecar["volumeMounts"]}
    assert {"home", "home-local", SHARED_TMP_VOLUME, RUN_USER_VOLUME} <= names


# --- slice 088: the tool-sidecar platform env block (CT-01..CT-08) ---------------------


def test_tool_sidecar_platform_block_matches_dev_container() -> None:
    # CT-01/CT-03/CT-04: BOTH tool forms carry the full block; the four plain vars carry the SAME
    # values as the dev container's, and the two token refs are structurally EQUAL to the dev
    # container's control-Secret refs (the kubelet resolves them — no value is copied anywhere).
    composed = _compose_manifest({**SAMPLE_MANIFEST, "tools": [_TOOL_RENAMED, {"use": "esp-idf"}]})
    dev_env = _dev_env_map(composed)
    for name in ("esp-idf-tool", "esp-idf"):
        env = {e["name"]: e for e in _sidecar(composed, name)["env"]}
        for var in (
            "KUBECODER_ENVIRONMENT_ID",
            "KUBECODER_CONTROL_PORT",
            "KUBECODER_WORK_ROOT",
            "KUBECODER_CONTROLLER_URL",
        ):
            assert env[var]["value"] == dev_env[var]["value"], (name, var)
        for var in ("KUBECODER_CONTROL_TOKEN", "KUBECODER_ENV_TOKEN"):
            assert env[var]["valueFrom"] == dev_env[var]["valueFrom"], (name, var)


def test_tool_sidecar_tool_name_is_own_container_name() -> None:
    # CT-05: KUBECODER_TOOL_NAME = the sidecar's OWN container name — two tool sidecars in one pod
    # carry distinct values (the dev container has no such var at all).
    composed = _compose_manifest({**SAMPLE_MANIFEST, "tools": [_TOOL_RENAMED, {"use": "esp-idf"}]})
    for name in ("esp-idf-tool", "esp-idf"):
        env = {e["name"]: e for e in _sidecar(composed, name)["env"]}
        assert env["KUBECODER_TOOL_NAME"] == {"name": "KUBECODER_TOOL_NAME", "value": name}
    assert "KUBECODER_TOOL_NAME" not in _dev_env_map(composed)


def test_tool_sidecar_author_declared_block_name_loses() -> None:
    # CT-02 (inline form): an inline tool declaring a block name (KUBECODER_ENVIRONMENT_ID=fake)
    # does NOT win — the controller's entry is emitted exactly once with its own value, on an env
    # with NO display name (the default shape: every block member is unconditional, so the override
    # cannot depend on the display name). A sibling author var survives.
    tool = {
        **_TOOL,
        "env": [
            {"name": "KUBECODER_ENVIRONMENT_ID", "value": "fake"},
            {"name": "K", "value": "v"},
        ],
    }
    pod = _compose_manifest({**SAMPLE_MANIFEST, "tools": [tool]}).pod
    sidecar = {c["name"]: c for c in pod["spec"]["initContainers"]}["esp-idf"]
    ids = [e for e in sidecar["env"] if e["name"] == "KUBECODER_ENVIRONMENT_ID"]
    assert ids == [{"name": "KUBECODER_ENVIRONMENT_ID", "value": ENV_ID}]
    assert {"name": "K", "value": "v"} in sidecar["env"]


def test_toolchain_author_declared_block_name_loses_including_valuefrom() -> None:
    # CT-02 (toolchain form): a catalog toolchain's raw container.env declaring block names — one
    # plain (KUBECODER_WORK_ROOT) and one as a valueFrom (KUBECODER_ENV_TOKEN pointing at a foreign
    # Secret) — loses to the controller's entries, exactly once each, with no duplicate. An
    # out-of-block raw valueFrom entry still passes through verbatim.
    config_dict = copy.deepcopy(SAMPLE_CONFIG)
    config_dict["toolchains"]["esp-idf"]["container"]["env"] = [
        {"name": "KUBECODER_WORK_ROOT", "value": "/elsewhere"},
        {"name": "KUBECODER_ENV_TOKEN", "valueFrom": {"secretKeyRef": {"name": "s", "key": "k"}}},
        {"name": "SECRET", "valueFrom": {"secretKeyRef": {"name": "s", "key": "k"}}},
    ]
    composed = _compose_manifest(
        {**SAMPLE_MANIFEST, "tools": [{"use": "esp-idf"}]}, config_dict=config_dict
    )
    sidecar = _sidecar(composed, "esp-idf")
    roots = [e for e in sidecar["env"] if e["name"] == "KUBECODER_WORK_ROOT"]
    assert roots == [{"name": "KUBECODER_WORK_ROOT", "value": "/work"}]
    tokens = [e for e in sidecar["env"] if e["name"] == "KUBECODER_ENV_TOKEN"]
    assert tokens == [
        {
            "name": "KUBECODER_ENV_TOKEN",
            "valueFrom": {"secretKeyRef": {"name": f"{ENV_ID}-control", "key": "selfActionToken"}},
        }
    ]
    assert {
        "name": "SECRET",
        "valueFrom": {"secretKeyRef": {"name": "s", "key": "k"}},
    } in sidecar["env"]


def test_tool_sidecar_excludes_dev_only_kubecoder_vars() -> None:
    # CT-06: KUBECODER_ENV_JSON / KUBECODER_TOOL_ACTIVATION_JSON / KUBECODER_ENVIRONMENT_NAME and
    # KUBECODER_MANUAL_URL are NOT projected onto a tool sidecar — composed WITH a display name,
    # the one case that would leak ENVIRONMENT_NAME — while the dev container keeps all four.
    composed = _compose_with_name_and_manifest(
        {**SAMPLE_MANIFEST, "tools": [_TOOL_RENAMED, {"use": "esp-idf"}]}, name="My Env"
    )
    excluded = {
        "KUBECODER_ENV_JSON",
        "KUBECODER_TOOL_ACTIVATION_JSON",
        "KUBECODER_ENVIRONMENT_NAME",
        "KUBECODER_MANUAL_URL",
    }
    assert excluded <= set(_dev_env_names(composed))
    for name in ("esp-idf-tool", "esp-idf"):
        env_names = {e["name"] for e in _sidecar(composed, name)["env"]}
        assert env_names.isdisjoint(excluded), name


def test_service_sidecar_gets_the_env_id_and_no_other_platform_env() -> None:
    # Slice 246 (R3): every service sidecar carries KUBECODER_ENVIRONMENT_ID as a plain value — and
    # that one platform variable alone. It is NOT routed through the tool-env seam (CT-07, slice
    # 088): no token, no HOME, no other member of the tool block, and no envFrom.
    composed = _compose_manifest({**SAMPLE_MANIFEST, "tools": [_TOOL]})
    for svc in ("minio", "postgres"):
        sidecar = _sidecar(composed, svc)
        assert sidecar["env"] == [{"name": "KUBECODER_ENVIRONMENT_ID", "value": ENV_ID}], svc
        assert "envFrom" not in sidecar, svc


def test_service_sidecar_tolerates_a_null_env_and_volume_mounts() -> None:
    # A catalog container whose ``env:`` or ``volumeMounts:`` key is present but empty (YAML null)
    # loads past the startup guard, so composition takes it as an empty list too.
    config_dict = copy.deepcopy(SAMPLE_CONFIG)
    config_dict["services"]["minio"]["container"].update(env=None, volumeMounts=None)
    sidecar = _sidecar(_compose_manifest(SAMPLE_MANIFEST, config_dict=config_dict), "minio")
    assert sidecar["env"] == [{"name": "KUBECODER_ENVIRONMENT_ID", "value": ENV_ID}]
    assert not sidecar["volumeMounts"]


# --- slice 135: a catalog service's declared `secrets` reach its sidecar ----------------


def _compose_secret_service(*, secrets=None, catalog=None, services=None):
    """Compose with the secrets-declaring catalog service selected by name. ``secrets`` replaces
    its declared map; ``catalog`` overrides the live admissible-name source."""
    config_dict = copy.deepcopy(SAMPLE_CONFIG)
    block = copy.deepcopy(SECRET_SERVICE_BLOCK)
    if secrets is not None:
        block["secrets"] = secrets
    config_dict["services"]["gitproxy"] = block
    return _compose_manifest(
        {**SAMPLE_MANIFEST, "services": services if services is not None else ["gitproxy"]},
        config_dict=config_dict,
        catalog=catalog,
    )


def test_service_secrets_compose_as_catalog_secret_key_refs() -> None:
    # The projection: each declared {ENV_VAR: catalog-key} pair becomes a secretKeyRef env entry on
    # the sidecar, APPENDED after the catalog container's own plain env (which survives untouched).
    composed = _compose_secret_service(
        secrets={"GITHUB_TOKEN": "github-rw", "OPENAI_API_KEY": "openai-api-key"}
    )

    assert _sidecar(composed, "gitproxy")["env"] == [
        {"name": "KUBECODER_ENVIRONMENT_ID", "value": ENV_ID},
        {"name": "GIT_USERNAME", "value": "x-access-token"},
        {
            "name": "GITHUB_TOKEN",
            "valueFrom": {"secretKeyRef": {"name": CATALOG_SECRET_NAME, "key": "github-rw"}},
        },
        {
            "name": "OPENAI_API_KEY",
            "valueFrom": {"secretKeyRef": {"name": CATALOG_SECRET_NAME, "key": "openai-api-key"}},
        },
    ]


def test_service_secret_refs_name_the_configured_catalog_secret() -> None:
    # The reason the field exists at all rather than hand-authored secretKeyRefs in values.yaml: the
    # Secret name is the controller's CONFIGURED one (Settings.catalog_secret_name, carried by the
    # SecretCatalog), never a literal — so a deployment that renames it stays consistent.
    composed = _compose_secret_service(
        catalog=fake_secret_catalog(SAMPLE_CATALOG_KEYS, name="other-catalog")
    )

    ref = _sidecar(composed, "gitproxy")["env"][-1]["valueFrom"]["secretKeyRef"]
    assert ref == {"name": "other-catalog", "key": "github-rw"}


def test_service_secrets_add_nothing_else_to_the_sidecar() -> None:
    # The narrowed CT-07 contract: declared secrets and the env id are all that cross. The sidecar
    # still carries no other KUBECODER_* variable, no envFrom, no home stack and no shared /tmp —
    # its mounts are exactly the catalog's plus the dataPath one.
    composed = _compose_secret_service()

    sidecar = _sidecar(composed, "gitproxy")
    assert [e["name"] for e in sidecar["env"]] == [
        "KUBECODER_ENVIRONMENT_ID",
        "GIT_USERNAME",
        "GITHUB_TOKEN",
    ]
    assert "envFrom" not in sidecar
    assert _mounts_map(sidecar) == {"svc-gitproxy": "/var/lib/gitproxy"}


# --- slice 246: a catalog service may mount /work (`mountWork`) -------------------------


def _compose_work_service(*, mount_work: bool, manifest=None, samba: bool = False):
    """Compose with the secrets-declaring catalog service selected, its ``mountWork`` set as
    given. ``manifest`` overrides SAMPLE_MANIFEST's keys; ``samba`` adds the samba block."""
    config_dict = copy.deepcopy(SAMPLE_CONFIG)
    config_dict["services"]["gitproxy"] = {
        **copy.deepcopy(SECRET_SERVICE_BLOCK),
        "mountWork": mount_work,
    }
    if samba:
        config_dict["samba"] = SAMBA_CONFIG_BLOCK
    return _compose_manifest(
        {**SAMPLE_MANIFEST, "services": ["gitproxy"], **(manifest or {})},
        config_dict=config_dict,
    )


def test_mount_work_service_mounts_work_and_every_shared_repo_like_samba() -> None:
    # A flagged service mounts /work read-write and each shared clone's overmount after it — the
    # mount set the samba share carries for /work, so the service resolves the same checkout the
    # dev container does. The catalog's dataPath mount is kept beside them.
    composed = _compose_work_service(mount_work=True, manifest={"repos": [_SHARED]}, samba=True)
    volume = f"sharedrepo-{repo_slug(_SHARED['url'], 'github.com')}"
    mounts = _sidecar(composed, "gitproxy")["volumeMounts"]
    assert mounts == [
        {"name": "work", "mountPath": "/work"},
        {"name": volume, "mountPath": "/work/libs/thing"},
        {"name": "svc-gitproxy", "mountPath": "/var/lib/gitproxy"},
    ]
    samba = _sidecar(composed, "samba")["volumeMounts"]
    assert [m for m in samba if m["name"] in {"work", volume}] == mounts[:2]
    dev = composed.pod["spec"]["containers"][0]["volumeMounts"]
    assert [m for m in dev if m["name"] == volume] == [mounts[1]]


def test_mount_work_service_gets_nothing_else_of_tool_parity() -> None:
    # R6: /work and the overmounts are ALL a flagged service gains — no home stack, HOME, token,
    # envFrom, shared /tmp or /run/user, .local, /dev/shm, /run/kubecoder, secretFiles, worker
    # image, env-config, nor the exec daemon's command. Its env is the env id plus what an
    # unflagged service already carries.
    composed = _compose_work_service(mount_work=True, manifest={"repos": [_SHARED]})
    sidecar = _sidecar(composed, "gitproxy")
    names = {m["name"] for m in sidecar["volumeMounts"]}
    slug = repo_slug(_SHARED["url"], "github.com")
    assert names == {"work", f"sharedrepo-{slug}", "svc-gitproxy"}
    assert names.isdisjoint(_NON_PARITY_BASE_MOUNTS)
    assert names.isdisjoint(_SHARED_RUNTIME_MOUNTS)
    assert SECRET_FILES_VOLUME_NAME not in names
    assert not any(n.startswith(("home", "shm-", "execsock-", "kubeconfig")) for n in names)
    assert [e["name"] for e in sidecar["env"]] == [
        "KUBECODER_ENVIRONMENT_ID",
        "GIT_USERNAME",
        "GITHUB_TOKEN",
    ]
    assert "envFrom" not in sidecar
    assert "command" not in sidecar and "args" not in sidecar
    assert "securityContext" not in sidecar  # the pod-level uid: the dev user's


def test_unflagged_service_mounts_no_work() -> None:
    # mountWork defaults to false: an entry leaving it unset, or setting it false, composes no
    # /work and no shared-repo overmount, even with a shared repo declared.
    set_false = _compose_work_service(mount_work=False, manifest={"repos": [_SHARED]})
    unset = _compose_manifest({**SAMPLE_MANIFEST, "repos": [_SHARED]})
    for composed, svc in ((set_false, "gitproxy"), (unset, "minio"), (unset, "postgres")):
        mounts = _sidecar(composed, svc).get("volumeMounts", [])
        assert not any(m["mountPath"].startswith("/work") for m in mounts), svc


def test_secret_service_selected_by_bare_name_publishes_no_port() -> None:
    # A declared-secrets service reaches terraform (slice 135's consumer) over the shared pod
    # network namespace only: selected by BARE NAME — no ``expose:`` — its catalog port stays
    # inside the pod and is folded into no env-tier Service entry. The catalog ``ports:`` entry
    # declares the port's TYPE, nothing more.
    composed = _compose_secret_service()

    assert _sidecar(composed, "gitproxy")  # the service IS composed — the assertion below is real
    ports = {p["name"]: p for p in composed.service["spec"]["ports"]}
    assert "web" in ports  # the manifest's own app port still is
    assert not any("gitproxy" in name for name in ports)
    assert not any(p["port"] == 6061 for p in ports.values())


# --- shared /tmp + /run/user runtime mounts (CT-04; TS-03) -----------------------------


def test_shared_runtime_volumes_are_plain_emptydirs() -> None:
    # TS-03-01: the shared /tmp and /run/user volumes are each a plain emptyDir ({} — no medium,
    # sizeLimit, or mode).
    vols = {v["name"]: v for v in _compose().pod["spec"]["volumes"]}
    assert vols[SHARED_TMP_VOLUME] == {"name": SHARED_TMP_VOLUME, "emptyDir": {}}
    assert vols[RUN_USER_VOLUME] == {"name": RUN_USER_VOLUME, "emptyDir": {}}


def test_shared_runtime_mounts_on_dev_and_every_tool_sidecar() -> None:
    # TS-03-02: the dev container and every tool sidecar carry the shared /tmp mount and the
    # /run/user/<home_uid> mount at identical paths (uid = storage.home_uid = 1000).
    composed = _compose_manifest({**SAMPLE_MANIFEST, "tools": [_TOOL_RENAMED, {"use": "esp-idf"}]})
    dev = composed.pod["spec"]["containers"][0]
    for container in (dev, _sidecar(composed, "esp-idf-tool"), _sidecar(composed, "esp-idf")):
        mounts = _mounts_map(container)
        assert mounts[SHARED_TMP_VOLUME] == "/tmp"
        assert mounts[RUN_USER_VOLUME] == "/run/user/1000"


def test_shared_runtime_scope_is_dev_and_tools_plus_the_moding_init() -> None:
    # TS-03-03, narrowed by slice 191 (R1): the share is scoped to the dev container + tool
    # sidecars, with ONE exception — the home-seed init mounts shared-tmp, and nothing but
    # shared-tmp, because setting the sticky bit requires the volume in a root container. Service
    # sidecars still get neither volume, and nobody outside this set gets either. Asserted as an
    # exact per-container intersection rather than a skip-list, so a second name silently joining
    # the exception fails here.
    pod = _compose_manifest({**SAMPLE_MANIFEST, "tools": [_TOOL]}).pod
    seen = set()
    for init in pod["spec"]["initContainers"]:
        if init["name"] == "esp-idf":
            continue  # the tool sidecar DOES get them (asserted elsewhere)
        names = {m["name"] for m in init.get("volumeMounts", [])}
        seen.add(init["name"])
        expected = {SHARED_TMP_VOLUME} if init["name"] == HOME_SEED_NAME else set()
        assert names & _SHARED_RUNTIME_MOUNTS == expected, init["name"]
    assert seen == {"minio", "postgres", POLICY_RENDER_NAME, HOME_SEED_NAME}  # not vacuous
    for container in pod["spec"]["containers"][1:]:
        names = {m["name"] for m in container.get("volumeMounts", [])}
        assert names.isdisjoint(_SHARED_RUNTIME_MOUNTS), container["name"]


def test_no_tmpdir_or_xdg_runtime_env_vars_set() -> None:
    # TS-03-04: A5 — the composer sets NO TMPDIR / XDG_RUNTIME_DIR env var (mounts only) on the dev
    # container.
    dev = _compose().pod["spec"]["containers"][0]
    names = {e["name"] for e in dev["env"]}
    assert "TMPDIR" not in names
    assert "XDG_RUNTIME_DIR" not in names


# --- shareProcessNamespace (CT-06; TS-04) ----------------------------------------------


def test_pod_shares_process_namespace() -> None:
    # TS-04-01: the env pod sets spec.shareProcessNamespace: True (pod-wide, D117).
    assert _compose().pod["spec"]["shareProcessNamespace"] is True


def test_pod_enable_service_links_untouched_by_this_slice() -> None:
    # TS-04-02: slice 040 owns enableServiceLinks; this slice neither adds nor removes it — it stays
    # present and False.
    assert _compose().pod["spec"]["enableServiceLinks"] is False


# --- per-tool /dev/shm (CT-08; TS-05) --------------------------------------------------


def test_inline_tool_shm_size_yields_memory_emptydir_on_that_sidecar() -> None:
    # TS-05-01: an inline tool declaring shmSize: 512Mi → a volume shm-<tool> that is a Memory
    # emptyDir with sizeLimit 512Mi, mounted at /dev/shm on exactly that sidecar.
    tool = {**_TOOL, "shmSize": "512Mi"}
    composed = _compose_manifest({**SAMPLE_MANIFEST, "tools": [tool]})
    vols = {v["name"]: v for v in composed.pod["spec"]["volumes"]}
    assert vols["shm-esp-idf"]["emptyDir"] == {"medium": "Memory", "sizeLimit": "512Mi"}
    mounts = _mounts_map(_sidecar(composed, "esp-idf"))
    assert mounts["shm-esp-idf"] == "/dev/shm"


def test_toolchain_shm_size_yields_memory_emptydir_on_that_sidecar() -> None:
    # TS-05-02: a toolchain whose catalog entry declares shmSize: 1Gi → a Memory emptyDir
    # shm-esp-idf (sizeLimit 1Gi) mounted at /dev/shm on that toolchain sidecar.
    config_dict = copy.deepcopy(SAMPLE_CONFIG)
    config_dict["toolchains"]["esp-idf"]["shmSize"] = "1Gi"
    composed = _compose_manifest(
        {**SAMPLE_MANIFEST, "tools": [{"use": "esp-idf"}]}, config_dict=config_dict
    )
    vols = {v["name"]: v for v in composed.pod["spec"]["volumes"]}
    assert vols["shm-esp-idf"]["emptyDir"] == {"medium": "Memory", "sizeLimit": "1Gi"}
    assert _mounts_map(_sidecar(composed, "esp-idf"))["shm-esp-idf"] == "/dev/shm"


def test_shm_only_on_declaring_sidecar_and_not_on_dev() -> None:
    # TS-05-03/TS-05-04: a tool WITH shmSize alongside one WITHOUT — only the declaring sidecar has
    # a /dev/shm mount; the non-declaring one has none, and the dev container has no shm-* /dev/shm.
    declaring = {**_TOOL, "name": "with-shm", "shmSize": "256Mi"}
    plain = {**_TOOL, "name": "no-shm"}
    composed = _compose_manifest({**SAMPLE_MANIFEST, "tools": [declaring, plain]})
    assert _mounts_map(_sidecar(composed, "with-shm"))["shm-with-shm"] == "/dev/shm"
    assert not any(
        m["mountPath"] == "/dev/shm" for m in _sidecar(composed, "no-shm")["volumeMounts"]
    )
    dev = composed.pod["spec"]["containers"][0]
    assert not any(m["mountPath"] == "/dev/shm" for m in dev["volumeMounts"])
    # exactly one shm volume in the pod (for the declaring tool)
    shm_vols = [v for v in composed.pod["spec"]["volumes"] if v["name"].startswith("shm-")]
    assert [v["name"] for v in shm_vols] == ["shm-with-shm"]


# --- tool-activation.json ConfigMap seam (CT-09; TS-06) --------------------------------


def _activation_map(composed) -> dict:
    return json.loads(composed.config_map(None)["data"][TOOL_ACTIVATION_CONFIG_KEY])


def test_activation_map_object_keyed_by_container_name_with_wrappers() -> None:
    # TS-02-02 (CT-03, slice 073 object form): an inline tool declaring activationWrapper + a
    # {use: esp-idf} toolchain whose catalog declares a wrapper → each value is the per-tool OBJECT
    # {execSocket, shell, skipParityChecks, activationWrapper}, keyed by container name (inline
    # .name, toolchain use). Every entry ALWAYS carries execSocket + shell + skipParityChecks
    # (defaults here); activationWrapper is present because both declare one.
    config_dict = copy.deepcopy(SAMPLE_CONFIG)
    config_dict["toolchains"]["esp-idf"]["activationWrapper"] = ["/opt/esp/export.sh"]
    tool = {**_TOOL_RENAMED, "activationWrapper": ["/opt/tool/env.sh", "--quiet"]}
    composed = _compose_manifest(
        {**SAMPLE_MANIFEST, "tools": [tool, {"use": "esp-idf"}]}, config_dict=config_dict
    )
    assert _activation_map(composed) == {
        "esp-idf-tool": {
            "execSocket": "/run/user/1000/cexec-esp-idf-tool.sock",
            "skipParityChecks": False,
            "activationWrapper": ["/opt/tool/env.sh", "--quiet"],
        },
        "esp-idf": {
            "execSocket": "/run/user/1000/cexec-esp-idf.sock",
            "skipParityChecks": False,
            "activationWrapper": ["/opt/esp/export.sh"],
        },
    }


def test_activation_map_omits_wrapper_key_but_keeps_defaults_object() -> None:
    # TS-02-01 (CT-03, semantics INVERTED by the clean break): a tool that declares NO wrapper still
    # gets an OBJECT — the defaults {shell, skipParityChecks} — with the activationWrapper key
    # OMITTED entirely (not null, not []). The wrapper-declaring toolchain carries the wrapper key.
    config_dict = copy.deepcopy(SAMPLE_CONFIG)
    config_dict["toolchains"]["esp-idf"]["activationWrapper"] = ["/opt/esp/export.sh"]
    composed = _compose_manifest(
        {**SAMPLE_MANIFEST, "tools": [_TOOL_RENAMED, {"use": "esp-idf"}]}, config_dict=config_dict
    )
    activation = _activation_map(composed)
    # the no-wrapper inline tool gets a defaults object with NO activationWrapper key
    assert activation["esp-idf-tool"] == {
        "execSocket": "/run/user/1000/cexec-esp-idf-tool.sock",
        "skipParityChecks": False,
    }
    assert "activationWrapper" not in activation["esp-idf-tool"]
    # the toolchain that declares a wrapper carries it alongside the defaults
    assert activation["esp-idf"] == {
        "execSocket": "/run/user/1000/cexec-esp-idf.sock",
        "skipParityChecks": False,
        "activationWrapper": ["/opt/esp/export.sh"],
    }


def test_activation_map_is_empty_object_when_no_tool_sidecar_is_composed() -> None:
    # TS-02-04 (CT-03, semantics INVERTED): a no-wrapper TOOL now yields an object (not an empty
    # map); the whole map is {} when composition emits no tool sidecar at all.
    with_tool = _compose_manifest({**SAMPLE_MANIFEST, "tools": [_TOOL]})
    assert _activation_map(with_tool) == {
        "esp-idf": {
            "execSocket": "/run/user/1000/cexec-esp-idf.sock",
            "skipParityChecks": False,
        }
    }
    # a no-tools manifest → the key is ALWAYS present and equals {}
    assert _compose().config_map(None)["data"][TOOL_ACTIVATION_CONFIG_KEY] == "{}"


def test_activation_map_run_properties_reach_channel() -> None:
    # TS-02-03 (CT-03): a catalog toolchain with skipParityChecks=true selected → its channel
    # object carries that run property verbatim. No activationWrapper key (none declared).
    config_dict = copy.deepcopy(SAMPLE_CONFIG)
    config_dict["toolchains"]["esp-idf"]["skipParityChecks"] = True
    composed = _compose_manifest(
        {**SAMPLE_MANIFEST, "tools": [{"use": "esp-idf"}]}, config_dict=config_dict
    )
    assert _activation_map(composed) == {
        "esp-idf": {
            "execSocket": "/run/user/1000/cexec-esp-idf.sock",
            "skipParityChecks": True,
        }
    }


def test_dev_env_points_at_tool_activation_json() -> None:
    # TS-06-04: the dev container carries KUBECODER_TOOL_ACTIVATION_JSON=/etc/kubecoder/
    # tool-activation.json as a plain value var (alongside KUBECODER_ENV_JSON); env-config is
    # mounted at /etc/kubecoder.
    composed = _compose()
    dev = composed.pod["spec"]["containers"][0]
    env = {e["name"]: e for e in dev["env"]}
    assert env["KUBECODER_TOOL_ACTIVATION_JSON"]["value"] == "/etc/kubecoder/tool-activation.json"
    assert "valueFrom" not in env["KUBECODER_TOOL_ACTIVATION_JSON"]  # a plain value
    assert env["KUBECODER_ENV_JSON"]["value"] == "/etc/kubecoder/env.json"  # its parallel
    mounts = _mounts_map(dev)
    assert mounts["env-config"] == "/etc/kubecoder"


def test_activation_map_stays_off_worker_env_json() -> None:
    # TS-06-05 (CN-01/RE-03): env.json (WorkerEnvConfig) carries NO activation key — the map is
    # strictly off the Go-codegen closure (a sibling ConfigMap key only).
    config_dict = copy.deepcopy(SAMPLE_CONFIG)
    config_dict["toolchains"]["esp-idf"]["activationWrapper"] = ["/opt/esp/export.sh"]
    composed = _compose_manifest(
        {**SAMPLE_MANIFEST, "tools": [{"use": "esp-idf"}]}, config_dict=config_dict
    )
    env_json = json.loads(composed.config_map(None)["data"]["env.json"])
    keys = " ".join(env_json).lower()
    assert "activation" not in keys
    assert "toolActivation" not in env_json and "tool_activation" not in env_json


# --- slice 125: the exec daemon as every tool sidecar's container command ---------------


def _daemon_socket(container: dict) -> str:
    """The socket path a composed sidecar's exec-daemon command binds."""
    binary, socket = container["command"]
    assert binary.endswith("/cexecd"), binary
    return socket


def test_parity_sidecar_daemon_binds_the_socket_the_channel_advertises() -> None:
    # Slice 125 (R3/R4): one derivation feeds both sides — the socket the composer tells the daemon
    # to bind IS the path cexec reads off the activation channel, so the two cannot drift. For a
    # parity sidecar both ends see the same shared /run/user/<uid> emptyDir, so it is one string.
    composed = _compose_manifest({**SAMPLE_MANIFEST, "tools": [_TOOL_RENAMED, {"use": "esp-idf"}]})
    activation = _activation_map(composed)
    for name in ("esp-idf-tool", "esp-idf"):
        sidecar = _sidecar(composed, name)
        assert sidecar["command"][0] == EXEC_DAEMON_BINARY  # out of the mounted ship image
        assert _daemon_socket(sidecar) == activation[name]["execSocket"]
        assert _daemon_socket(sidecar) == f"/run/user/1000/cexec-{name}.sock"
    # named for the container it serves → two tools never collide on one socket
    assert len({activation[n]["execSocket"] for n in activation}) == 2
    # and the directory holding them is the shared runtime mount BOTH ends already carry
    dev_mounts = _mounts_map(composed.pod["spec"]["containers"][0])
    assert dev_mounts[RUN_USER_VOLUME] == "/run/user/1000"
    assert _mounts_map(_sidecar(composed, "esp-idf"))[RUN_USER_VOLUME] == "/run/user/1000"


def test_parity_sidecar_mounts_the_ship_image_where_its_daemon_argv_resolves() -> None:
    # Slice 125: the parity half of TS-03-02's mount assertion — the shape every tool sidecar but
    # the isolated build tool takes. The composed command names a binary INSIDE the worker
    # ImageVolume, so the mount must land the ship image read-only at exactly the prefix that argv
    # resolves under; a mount path that drifts from the argv ships a sidecar that CrashLoopBackOffs
    # before the dev container can start. Both ends are pinned as literals, not as the constants
    # agreeing with themselves.
    composed = _compose_manifest({**SAMPLE_MANIFEST, "tools": [_TOOL_RENAMED, {"use": "esp-idf"}]})
    for name in ("esp-idf-tool", "esp-idf"):
        sidecar = _sidecar(composed, name)
        mount = {m["name"]: m for m in sidecar["volumeMounts"]}[WORKER_VOLUME_NAME]
        assert mount == {
            "name": WORKER_VOLUME_NAME,
            "mountPath": "/opt/kubecoder/bin",
            "readOnly": True,
        }
        assert mount["mountPath"] == WORKER_BIN_DIR  # D121, the same path the dev container uses
        assert sidecar["command"][0] == "/opt/kubecoder/bin/cexecd"
        assert sidecar["command"][0].startswith(f"{mount['mountPath']}/")


def test_only_daemon_bearing_containers_are_on_the_activation_channel() -> None:
    # Slice 125 (ruling): the execSocket key IS reachability — cexec refuses a target that has no
    # entry. So the channel's key set must equal the set of containers that actually run a daemon:
    # tool + toolchain sidecars. Service sidecars, samba and the home-seed init run their own
    # workloads, get no daemon and no socket, and are deliberately not reachable by cexec.
    composed = _compose_manifest(
        {**SAMPLE_MANIFEST, "tools": [_TOOL_RENAMED, {"use": "esp-idf"}]},
        config_dict={**copy.deepcopy(SAMPLE_CONFIG), "samba": SAMBA_CONFIG_BLOCK},
    )
    with_daemon = {
        c["name"]
        for c in composed.pod["spec"]["initContainers"]
        if c.get("command", [""])[0].endswith("/cexecd")
    }
    assert with_daemon == {"esp-idf-tool", "esp-idf"}
    assert set(_activation_map(composed)) == with_daemon
    # the untouched containers keep their own command and gain neither the worker image nor a socket
    for name in ("minio", "postgres", "samba", "home-seed"):
        other = _sidecar(composed, name)
        mounts = {m["name"] for m in other.get("volumeMounts", [])}
        assert WORKER_VOLUME_NAME not in mounts, name
        assert not any(n.startswith("execsock-") for n in mounts), name


# --- parity scope exclusion + no-tools (CT-10 / RE-02; TS-07) --------------------------


def test_parity_scope_excludes_service_init_and_worker() -> None:
    # TS-07-01: with services + an inline tool + a toolchain, none of the service sidecars / the
    # home-seed init gains the parity stack (no home overlays, no HOME, no /run/user, no parity
    # /tmp, no .local, no /dev/shm); the worker ImageVolume stays byte-unchanged. The home-seed
    # init's aside mount of shared-tmp at /shared-tmp (slice 191) is not a parity mount.
    composed = _compose_manifest({**SAMPLE_MANIFEST, "tools": [_TOOL_RENAMED, {"use": "esp-idf"}]})
    tool_names = {"esp-idf", "esp-idf-tool"}
    for init in composed.pod["spec"]["initContainers"]:
        if init["name"] in tool_names:
            continue
        names = {m["name"] for m in init.get("volumeMounts", [])}
        # no parity mounts leaked into a service / home-seed container. (home-seed legitimately
        # mounts the `home` base volume aside at /shared-home — pre-055, not a parity mount — and
        # since slice 191 the shared-tmp volume aside at /shared-tmp for its sticky-bit chmod; both
        # are asides, not parity mounts, so neither is asserted absent for it. The parity home
        # OVERLAYS and /run/user are, for every one of these containers.)
        assert not any(n.startswith("home-") for n in names), init["name"]
        assert RUN_USER_VOLUME not in names, init["name"]
        if init["name"] != HOME_SEED_NAME:
            assert SHARED_TMP_VOLUME not in names, init["name"]
        assert not any(n.startswith("shm-") for n in names), init["name"]
        env_names = {e["name"] for e in init.get("env", [])}
        assert "HOME" not in env_names, init["name"]


def test_no_tools_manifest_still_gets_parity_uplift() -> None:
    # TS-07-02: a no-tools manifest composes the dev container WITH the parity uplift (shared /tmp +
    # /run/user) and shareProcessNamespace, and adds no tool sidecars.
    composed = _compose()  # SAMPLE_MANIFEST declares no tools
    dev = composed.pod["spec"]["containers"][0]
    mounts = _mounts_map(dev)
    assert mounts[SHARED_TMP_VOLUME] == "/tmp"
    assert mounts[RUN_USER_VOLUME] == "/run/user/1000"
    assert composed.pod["spec"]["shareProcessNamespace"] is True
    init_names = {c["name"] for c in composed.pod["spec"]["initContainers"]}
    assert init_names == {"minio", "postgres", "policy-render", "home-seed"}  # no tool sidecars


def test_dev_mounts_are_append_only_shared_runtime_at_end() -> None:
    # TS-01-01 (CT-01): the dev container's mount list carries the two shared-runtime mounts
    # appended at the END. Assert the home-stack order verbatim (the system list's four VS Code
    # dirs, then the profile's .cache), then the runtime mounts.
    dev = _compose().pod["spec"]["containers"][0]
    ordered = [(m["name"], m["mountPath"]) for m in dev["volumeMounts"]]
    expected_head = [
        ("worker", "/opt/kubecoder/bin"),
        ("vsix", "/opt/kubecoder/share"),
        ("env-config", "/etc/kubecoder"),
        ("work", "/work"),
        ("state", "/var/lib/kubecoder-worker"),
        ("run-kubecoder", "/run/kubecoder"),
        ("etc-claude-code", "/etc/claude-code"),
        ("home", "/home/ubuntu"),
        ("home-local", "/home/ubuntu/.local"),
        ("home-kube", "/home/ubuntu/.kube"),
        ("home-vscode-cli-servers", "/home/ubuntu/.vscode-cli-servers"),
        ("home-vscode-server", "/home/ubuntu/.vscode-server"),
        ("home-vscode-remote-containers", "/home/ubuntu/.vscode-remote-containers"),
        ("home-vscode-cli-data", "/home/ubuntu/.vscode-cli-data"),
        ("home-cache", "/home/ubuntu/.cache"),
        ("kubeconfig", "/home/ubuntu/.kube/config"),
    ]
    assert ordered[: len(expected_head)] == expected_head
    assert ordered[len(expected_head) :] == [
        (SHARED_TMP_VOLUME, "/tmp"),
        (RUN_USER_VOLUME, "/run/user/1000"),
    ]


def test_inline_tool_no_new_fields_composes_with_parity_and_no_shm() -> None:
    # TS-07-03 (slice 073 clean break): an inline ManifestTool with neither activationWrapper nor
    # shmSize composes with the parity stack and no /dev/shm mount; its tool-activation entry is the
    # defaults object (its socket, shell bash, skipParityChecks false, NO activationWrapper key) —
    # every tool now gets an object, not just wrapper-declaring ones.
    composed = _compose_manifest({**SAMPLE_MANIFEST, "tools": [_TOOL]})
    sidecar = _sidecar(composed, "esp-idf")
    mounts = _mounts_map(sidecar)
    assert mounts[SHARED_TMP_VOLUME] == "/tmp"
    assert not any(m["mountPath"] == "/dev/shm" for m in sidecar["volumeMounts"])
    assert not any(v["name"].startswith("shm-") for v in composed.pod["spec"]["volumes"])
    assert _activation_map(composed) == {
        "esp-idf": {
            "execSocket": "/run/user/1000/cexec-esp-idf.sock",
            "skipParityChecks": False,
        }
    }


# --- new pod volume-name uniqueness (REQ-14; TS-08) ------------------------------------


def test_new_pod_volume_names_are_unique() -> None:
    # TS-08-01: a rich manifest (services + inline tool + toolchain + home overlays + a
    # shmSize-declaring tool) composes a pod whose volume names are ALL unique — the shared /tmp,
    # /run/user, and shm-<container> names collide with nothing.
    config_dict = copy.deepcopy(SAMPLE_CONFIG)
    config_dict["toolchains"]["esp-idf"]["shmSize"] = "1Gi"
    shm_tool = {**_TOOL_RENAMED, "shmSize": "512Mi"}
    composed = _compose_manifest(
        {
            **SAMPLE_MANIFEST,
            "tools": [shm_tool, {"use": "esp-idf"}],
            "homeOverlays": [".gradle", ".m2"],
        },
        config_dict=config_dict,
    )
    names = [v["name"] for v in composed.pod["spec"]["volumes"]]
    assert len(names) == len(set(names)), names
    # sanity: the new names really are present
    assert {SHARED_TMP_VOLUME, RUN_USER_VOLUME, "shm-esp-idf-tool", "shm-esp-idf"} <= set(names)


def test_toolchain_home_overlays_join_persistent_tier() -> None:
    # TS-POD-02 (CT-05): a selected toolchain's home_overlays (.espressif) becomes one hostPath
    # volume home-espressif at <env-id>/home/.espressif mounted at $HOME/.espressif, after the
    # system + manifest overlays, with no duplicate.
    composed = _compose_manifest({**SAMPLE_MANIFEST, "tools": [{"use": "esp-idf"}]})
    vols = _vols(composed)
    mounts = _dev_mounts(composed)
    assert vols["home-espressif"]["hostPath"]["path"] == f"/zpool-dev/{ENV_REL}/home/.espressif"
    assert mounts["home-espressif"] == "/home/ubuntu/.espressif"
    # ordering: the toolchain overlay lands AFTER the system list, the profile's + any manifest
    # overlays
    persistent = [
        v["name"]
        for v in composed.pod["spec"]["volumes"]
        if v["name"].startswith("home-") and "hostPath" in v
    ]
    assert persistent[-1] == "home-espressif"
    assert persistent.count("home-espressif") == 1


def test_toolchain_overlay_dedups_with_manifest_and_system() -> None:
    # TS-POD-03: an EXACT-dirname repeat across sources (a toolchain overlay also named by the
    # manifest, and one duplicating the profile's) dedups to exactly one volume each.
    config_dict = copy.deepcopy(SAMPLE_CONFIG)
    config_dict["toolchains"]["esp-idf"]["homeOverlays"] = [".cache", ".gradle"]
    composed = _compose_manifest(
        {**SAMPLE_MANIFEST, "tools": [{"use": "esp-idf"}], "homeOverlays": [".gradle"]},
        config_dict=config_dict,
    )
    vols = [v["name"] for v in composed.pod["spec"]["volumes"]]
    assert vols.count("home-cache") == 1  # toolchain .cache dedups the profile's .cache
    assert vols.count("home-gradle") == 1  # toolchain .gradle dedups the manifest .gradle


def test_toolchain_exposed_ports_on_service() -> None:
    # TS-POD-04 (CT-06): a {use, expose} selector exposes <toolchain>-<port> on the env Service,
    # the port type read from the catalog (esp-idf:8080 is tcp).
    composed = _compose_manifest(
        {**SAMPLE_MANIFEST, "tools": [{"use": "esp-idf", "expose": [8080]}]}
    )
    ports = {p["name"]: p for p in composed.service["spec"]["ports"]}
    assert ports["esp-idf-8080"]["port"] == 8080
    assert ports["esp-idf-8080"]["protocol"] == "TCP"


def test_toolchain_exposing_nothing_adds_no_service_ports() -> None:
    # TS-POD-04: a toolchain selected without expose adds nothing to the Service.
    composed = _compose_manifest({**SAMPLE_MANIFEST, "tools": [{"use": "esp-idf"}]})
    names = {p["name"] for p in composed.service["spec"]["ports"]}
    assert not any(n.startswith("esp-idf-") for n in names)


def test_toolchain_exposed_port_collision_rejected() -> None:
    # TS-POD-05: a toolchain-exposed port whose emitted name collides with an app port name is
    # rejected via _reject_colliding_service_ports.
    manifest_dict = {
        **SAMPLE_MANIFEST,
        "tools": [{"use": "esp-idf", "expose": [8080]}],
        "ports": [{"name": "esp-idf-8080", "port": 5000, "type": "http"}],
    }
    with pytest.raises(ManifestInvalid) as exc:
        _compose_manifest(manifest_dict)
    assert "esp-idf-8080" in str(exc.value)


def test_unknown_toolchain_use_refuses_the_environment() -> None:
    # TS-POD-07 (CT-14), and slice 153's inversion of slice 099's A9 drop: a selector naming no
    # catalog toolchain refuses the transition instead of being composed around. The ghost is
    # declared BETWEEN two resolvable entries, so a walk that only looked at the first or the last
    # would still pass while missing it.
    with pytest.raises(ManifestInvalid) as exc:
        _compose_manifest(
            {
                **SAMPLE_MANIFEST,
                "tools": [{"use": "esp-idf", "expose": [8080]}, {"use": "ghost"}, _TOOL_RENAMED],
            }
        )
    assert "ghost" in str(exc.value)
    # ...and the entries that DO resolve are not implicated by the message.
    assert "esp-idf" not in str(exc.value)


def test_a_toolchain_named_like_a_reserved_container_refuses_whether_or_not_it_resolves() -> None:
    # The fork slice 099's A9 opened and 153 closes: a dangling selector used to lose its
    # reserved-name collision along with everything else it contributed (it was "both absent and
    # fatal at once"), so which refusal fired depended on whether the catalog happened to hold the
    # entry. Both spellings now refuse — the sibling below with the catalog entry present, this one
    # without it — so the outcome no longer turns on catalog membership.
    with pytest.raises(ManifestInvalid):
        _compose_manifest({**SAMPLE_MANIFEST, "tools": [{"use": "home-seed"}]})


@pytest.mark.parametrize("reserved", ["home-seed", "policy-render"])
def test_toolchain_reserved_name_collision_rejected(reserved: str) -> None:
    # TS-POD-08 (CT-04): a selector whose effective name (use) equals a reserved controller-emitted
    # container name is rejected via _reject_reserved_tool_names (walking effective names). Add a
    # toolchain of that name to the catalog so the selector resolves but the name collides.
    config_dict = copy.deepcopy(SAMPLE_CONFIG)
    config_dict["toolchains"][reserved] = {
        "container": {
            "image": "registry:5000/x:latest",
            "command": ["sleep", "infinity"],
            "resources": {"limits": {"memory": "1Gi"}},
        }
    }
    with pytest.raises(ManifestInvalid) as exc:
        _compose_manifest(
            {**SAMPLE_MANIFEST, "tools": [{"use": reserved}]}, config_dict=config_dict
        )
    assert reserved in str(exc.value)


def test_manifest_vs_toolchain_derived_name_collision_rejected() -> None:
    # TS-POD-09 (CT-05): a manifest overlay 'gradle' and a toolchain overlay '.gradle' both derive
    # home-gradle — rejected at the admission seam, naming both sources.
    config_dict = copy.deepcopy(SAMPLE_CONFIG)
    config_dict["toolchains"]["esp-idf"]["homeOverlays"] = [".gradle"]
    with pytest.raises(ManifestInvalid) as exc:
        _compose_manifest(
            {**SAMPLE_MANIFEST, "tools": [{"use": "esp-idf"}], "homeOverlays": ["gradle"]},
            config_dict=config_dict,
        )
    msg = str(exc.value)
    assert "home-gradle" in msg
    assert "manifest" in msg and "toolchain" in msg  # both sources named


def test_toolchain_dns1123_unsafe_overlay_rejected() -> None:
    # TS-POD-10: a selected toolchain declaring a DNS-1123-unsafe overlay is rejected (unrealizable
    # derived volume name), naming the toolchain source.
    config_dict = copy.deepcopy(SAMPLE_CONFIG)
    config_dict["toolchains"]["esp-idf"]["homeOverlays"] = [".Foo"]
    with pytest.raises(ManifestInvalid) as exc:
        _compose_manifest(
            {**SAMPLE_MANIFEST, "tools": [{"use": "esp-idf"}]}, config_dict=config_dict
        )
    assert "home-Foo" in str(exc.value)


def test_no_toolchains_composes_unchanged_persistent_set() -> None:
    # TS-POD-06 (RE-01): a manifest with NO toolchains and NO overlays → the persistent set is
    # exactly the system list's four VS Code dirs + the profile's .cache; .npm/.npm-global are
    # absent (reclaimed by slice 116) — no toolchain sidecars.
    composed = _compose()  # SAMPLE_MANIFEST declares no tools
    persistent = {
        v["name"]
        for v in composed.pod["spec"]["volumes"]
        if v["name"].startswith("home-") and "hostPath" in v
    }
    assert persistent == {
        "home-cache",
        "home-vscode-cli-servers",
        "home-vscode-server",
        "home-vscode-remote-containers",
        "home-vscode-cli-data",
    }


def test_service_port_name_collides_with_service_split_rejected() -> None:
    # CT-01 (TS-01-01): an app port literally named 'minio-9000-tcp' AND an opted-in tcp/udp
    # service port minio:9000 (the composer splits it into minio-9000-tcp / minio-9000-udp) emit
    # two spec.ports[] named 'minio-9000-tcp' — a collision the raw-name schema validator can't see
    # (the raw names 'minio-9000-tcp' and 'minio' are distinct). compose() must raise
    # ManifestInvalid with a message naming the colliding emitted port.
    config_dict = copy.deepcopy(SAMPLE_CONFIG)
    config_dict["services"]["minio"]["ports"] = [{"port": 9000, "type": "tcp/udp"}]
    manifest_dict = {
        **SAMPLE_MANIFEST,
        "services": [{"use": "minio", "expose": [9000]}, "postgres"],
        "ports": [{"name": "minio-9000-tcp", "port": 5000, "type": "tcp"}],
    }
    with pytest.raises(ManifestInvalid) as exc:
        _compose_manifest(manifest_dict, config_dict=config_dict)
    assert "minio-9000-tcp" in str(exc.value)


def test_service_port_split_only_collision_rejected() -> None:
    # CT-02 (TS-01-02): a collision visible ONLY after the tcp/udp split — an app port named
    # 'dual-tcp' plus an app port 'dual' of type tcp/udp (split emits 'dual-tcp'). The raw port
    # names ('dual-tcp', 'dual') are distinct, so Manifest._validate_port_names passes; only the
    # composer's emitted-set dedup catches it.
    manifest_dict = {
        **SAMPLE_MANIFEST,
        "services": [],
        "ports": [
            {"name": "dual-tcp", "port": 5000, "type": "tcp"},
            {"name": "dual", "port": 6000, "type": "tcp/udp"},
        ],
    }
    with pytest.raises(ManifestInvalid) as exc:
        _compose_manifest(manifest_dict)
    assert "dual-tcp" in str(exc.value)


def test_service_port_names_no_false_positive_on_clean_manifest() -> None:
    # CT-03 (TS-01-03): a clean manifest — plain app ports, a legitimately-unique tcp/udp split,
    # and opted-in service ports whose <service>-<port> names don't alias any app-port name —
    # composes without raising and yields the expected unique Service-port-name set.
    config_dict = copy.deepcopy(SAMPLE_CONFIG)
    config_dict["services"]["minio"]["ports"] = [{"port": 9000, "type": "http"}]
    manifest_dict = {
        **SAMPLE_MANIFEST,
        "services": [{"use": "minio", "expose": [9000]}, "postgres"],
        "ports": [
            {"name": "web", "port": 5000, "type": "http"},
            {"name": "dual", "port": 8000, "type": "tcp/udp"},
        ],
    }
    composed = _compose_manifest(manifest_dict, config_dict=config_dict)
    names = [p["name"] for p in composed.service["spec"]["ports"]]
    assert names == ["web", "dual-tcp", "dual-udp", "minio-9000"]
    assert len(names) == len(set(names))  # all unique → no false positive


@pytest.mark.parametrize("reserved", ["dev", "home-seed", "policy-render"])
def test_tool_name_collision_rejected(reserved: str) -> None:
    # CT-05/TS-04-01: a tool named after a controller-emitted container (the dev container name
    # 'dev', the home-seed init or the policy-render init) is rejected as a manifest validation
    # error from compose().
    # 'worker-app' is no longer reserved (the worker-staging init is gone — D121).
    tool = {**_TOOL, "name": reserved}
    with pytest.raises(ManifestInvalid):
        _compose_manifest({**SAMPLE_MANIFEST, "tools": [tool]})


def test_worker_app_tool_name_now_accepted() -> None:
    # CT-05/TS-04-02: a tool literally named 'worker-app' composes cleanly now that the
    # worker-staging init is retired (D121) — it collides with no emitted container — and yields a
    # sidecar named 'worker-app'.
    composed = _compose_manifest({**SAMPLE_MANIFEST, "tools": [{**_TOOL, "name": "worker-app"}]})
    init_names = {c["name"] for c in composed.pod["spec"]["initContainers"]}
    assert "worker-app" in init_names


def test_tool_name_collision_nameless_profile_does_not_crash() -> None:
    # CT-04 (M1): a profile whose mainContainer omits 'name' must not turn the reserved-name
    # derivation into a KeyError/500 — the dev-name entry is simply absent (read via .get('name')).
    # A tool named 'home-seed' still raises ManifestInvalid; a non-colliding tool composes cleanly.
    config_dict = copy.deepcopy(SAMPLE_CONFIG)
    config_dict["profiles"]["claude-dev"]["mainContainer"].pop("name")

    # the home-seed init name still fires
    with pytest.raises(ManifestInvalid):
        _compose_manifest(
            {**SAMPLE_MANIFEST, "tools": [{**_TOOL, "name": "home-seed"}]},
            config_dict=config_dict,
        )

    # a non-colliding tool composes cleanly (no KeyError, no 500)
    composed = _compose_manifest({**SAMPLE_MANIFEST, "tools": [_TOOL]}, config_dict=config_dict)
    assert "esp-idf" in {c["name"] for c in composed.pod["spec"]["initContainers"]}


# --- no Kubernetes exec grant, no SA credential (slice 125) ----------------------------


def test_pod_names_no_service_account_and_keeps_automount_off() -> None:
    # Slice 125: nothing in the pod calls the API server, so the pod names no ServiceAccount at all
    # (it runs under the namespace default) — and automountServiceAccountToken STAYS the literal
    # False (D136), so the kubelet injects no token anywhere. It is a pod-spec field, never a
    # container field, so no container may carry it as False (that would be a silent no-op).
    pod = _compose().pod
    assert "serviceAccountName" not in pod["spec"]
    assert pod["spec"]["automountServiceAccountToken"] is False
    for container in pod["spec"]["containers"] + pod["spec"]["initContainers"]:
        assert container.get("automountServiceAccountToken") is not False


def test_no_container_carries_an_sa_credential() -> None:
    # Slice 125: the projected sa-token volume is gone with the transport that read it. Asserted
    # over the FULL sidecar spread (service sidecars, an inline tool, a toolchain sidecar and
    # Samba) and over both the volume list and every container's mounts, so no builder can
    # reintroduce a token by any route.
    config_dict = copy.deepcopy(SAMPLE_CONFIG)
    config_dict["samba"] = SAMBA_CONFIG_BLOCK
    composed = _compose_manifest(
        {**SAMPLE_MANIFEST, "tools": [_TOOL_RENAMED, {"use": "esp-idf"}]},
        config_dict=config_dict,
    )
    pod = composed.pod
    # sanity: this manifest really composed the full sidecar spread the absence must hold across.
    init_names = {c["name"] for c in pod["spec"]["initContainers"]}
    assert {
        "minio",
        "postgres",
        "esp-idf-tool",
        "esp-idf",
        "samba",
        "home-seed",
    } <= init_names

    assert not [v for v in pod["spec"]["volumes"] if "projected" in v]
    for container in [*pod["spec"]["initContainers"], *pod["spec"]["containers"]]:
        paths = {m["mountPath"] for m in container.get("volumeMounts", [])}
        assert "/var/run/secrets/kubernetes.io/serviceaccount" not in paths, container["name"]


def test_dev_container_carries_no_pod_name() -> None:
    # Slice 125: POD_NAME existed only so cexec knew which pod to exec into. The downward-API
    # projection goes with the transport, and so does its PLATFORM_ENV_NAMES reservation — a name
    # reserved against a value nothing sets is a tombstone.
    dev = _compose().pod["spec"]["containers"][0]
    assert "POD_NAME" not in {e["name"] for e in dev["env"]}


def test_no_tools_adds_no_extra_containers() -> None:
    # RE-01/TS-03-02: an env with no tools composes its dev container and adds no tool containers
    # beyond the service sidecars and the composer's two inits (the worker-staging init is gone —
    # D121).
    pod = _compose().pod  # SAMPLE_MANIFEST declares no tools
    init_names = {c["name"] for c in pod["spec"]["initContainers"]}
    assert init_names == {"minio", "postgres", "policy-render", "home-seed"}


# --- slice 012: kubeconfig file-projection + two-level grant resolution (D085) ----------


def _config_with_grant_defaults(dev: bool, prd: bool) -> dict:
    """SAMPLE_CONFIG with the two elevated entries' deployment-default grants set."""
    defaults = {"kubeDevWrite": dev, "kubePrdWrite": prd}
    entries = []
    for entry in SAMPLE_CONFIG["kubeconfigs"]:
        grant = entry.get("grant")
        if grant is not None:
            entry = {**entry, "grant": {**grant, "default": defaults[grant["name"]]}}
        entries.append(entry)
    return {**SAMPLE_CONFIG, "kubeconfigs": entries}


def _compose_with_grants(
    *,
    global_dev: bool = False,
    global_prd: bool = False,
    manifest_dev: bool | None = None,
    manifest_prd: bool | None = None,
):
    """Compose an env with the given per-entry grant defaults + manifest tri-state caps."""
    config = ControllerConfig.model_validate(_config_with_grant_defaults(global_dev, global_prd))
    caps: dict[str, object] = {"github": "rw"}
    if manifest_dev is not None:
        caps["kubeDevWrite"] = manifest_dev
    if manifest_prd is not None:
        caps["kubePrdWrite"] = manifest_prd
    manifest = Manifest.model_validate({**SAMPLE_MANIFEST, "capabilities": caps})
    composer = PodComposer(config, "kubecoder-prd", fake_secret_catalog(), SAMPLE_DEPLOYMENT_ID)
    return composer.compose(
        ENV_ID,
        "pvginkel/DA",
        manifest,
        "tok",
        f"{ENV_ID}.self-tok",
        "checksum-key",
        None,
        catalog_names=composer.catalog_names(),
    )


def _kube_volumes(composed) -> dict[str, dict]:
    return {v["name"]: v for v in composed.pod["spec"]["volumes"]}


def _kube_mounts(composed) -> dict[str, dict]:
    dev = composed.pod["spec"]["containers"][0]
    return {m["name"]: m for m in dev["volumeMounts"]}


def test_base_kubeconfig_always_projected() -> None:
    # TS-01-01: no grants → exactly the base kubeconfig volume + a subPath mount at
    # ~/.kube/config; the volume selects the 'kubeconfig' catalog key (non-optional); no write
    # volume/mount exists.
    composed = _compose_with_grants()
    vols = _kube_volumes(composed)
    mounts = _kube_mounts(composed)

    assert vols["kubeconfig"]["secret"]["secretName"] == "kubecoder-secret-catalog"
    assert vols["kubeconfig"]["secret"]["items"] == [{"key": "kubeconfig", "path": "config"}]
    assert "optional" not in vols["kubeconfig"]["secret"]  # fail-loud (D-A2)

    assert mounts["kubeconfig"]["mountPath"] == "/home/ubuntu/.kube/config"
    assert mounts["kubeconfig"]["subPath"] == "config"
    assert mounts["kubeconfig"]["readOnly"] is True

    assert "kubeconfig-dev-write" not in vols
    assert "kubeconfig-dev-write" not in mounts
    assert "kubeconfig-prd-write" not in vols
    assert "kubeconfig-prd-write" not in mounts


def test_dev_write_kubeconfig_projected_when_granted() -> None:
    # TS-01-02: effective kubeDevWrite → additionally project kubeconfig-dev-write at
    # ~/.kube/config-dev-write; base still present.
    composed = _compose_with_grants(manifest_dev=True)
    vols = _kube_volumes(composed)
    mounts = _kube_mounts(composed)

    assert vols["kubeconfig-dev-write"]["secret"]["items"] == [
        {"key": "kubeconfig-dev-write", "path": "config-dev-write"}
    ]
    assert mounts["kubeconfig-dev-write"]["mountPath"] == "/home/ubuntu/.kube/config-dev-write"
    assert mounts["kubeconfig-dev-write"]["subPath"] == "config-dev-write"
    assert mounts["kubeconfig-dev-write"]["readOnly"] is True
    assert "kubeconfig" in vols  # base still present
    assert "kubeconfig-prd-write" not in vols


def test_prd_write_kubeconfig_projected_when_granted() -> None:
    # TS-01-03: effective kubePrdWrite → additionally project kubeconfig-prd-write at
    # ~/.kube/config-prd-write; base still present.
    composed = _compose_with_grants(manifest_prd=True)
    vols = _kube_volumes(composed)
    mounts = _kube_mounts(composed)

    assert vols["kubeconfig-prd-write"]["secret"]["items"] == [
        {"key": "kubeconfig-prd-write", "path": "config-prd-write"}
    ]
    assert mounts["kubeconfig-prd-write"]["mountPath"] == "/home/ubuntu/.kube/config-prd-write"
    assert mounts["kubeconfig-prd-write"]["subPath"] == "config-prd-write"
    assert mounts["kubeconfig-prd-write"]["readOnly"] is True
    assert "kubeconfig" in vols
    assert "kubeconfig-dev-write" not in vols


def test_no_write_kubeconfig_without_grant() -> None:
    # TS-01-04: both grants false → no write volume/mount at all, base present.
    composed = _compose_with_grants(manifest_dev=False, manifest_prd=False)
    vols = _kube_volumes(composed)
    mounts = _kube_mounts(composed)
    assert "kubeconfig" in vols
    assert "kubeconfig-dev-write" not in vols and "kubeconfig-dev-write" not in mounts
    assert "kubeconfig-prd-write" not in vols and "kubeconfig-prd-write" not in mounts


def _env_json(composed) -> dict:
    return json.loads(composed.config_map(None)["data"]["env.json"])


def _env_kube_files(composed) -> list[str]:
    """The kubeconfig file names the worker is told this env carries."""
    return [entry["file"] for entry in _env_json(composed)["kubeconfigs"]]


def test_dev_grant_two_level_truth_table() -> None:
    # TS-01-07: per-grant two-level resolution for dev — manifest tri-state overrides the global
    # default; absent inherits. config-dev-write projected iff effective; base always; the
    # env.json present-flag matches the projection in every branch.
    cases = [
        # (global, manifest, expected_effective)
        (False, None, False),  # default off
        (True, None, True),  # inherit on absent
        (False, True, True),  # opt-in
        (True, False, False),  # opt-out
    ]
    for global_dev, manifest_dev, expected in cases:
        composed = _compose_with_grants(global_dev=global_dev, manifest_dev=manifest_dev)
        vols = _kube_volumes(composed)
        mounts = _kube_mounts(composed)
        msg = f"global={global_dev} manifest={manifest_dev}"
        assert ("kubeconfig-dev-write" in vols) is expected, msg
        assert ("kubeconfig-dev-write" in mounts) is expected, msg
        assert "kubeconfig" in vols, msg  # the ungranted base entry always projected
        assert ("config-dev-write" in _env_kube_files(composed)) is expected, msg


def test_prd_grant_two_level_truth_table() -> None:
    # TS-01-08: same four-branch resolution for the prd grant.
    cases = [
        (False, None, False),
        (True, None, True),
        (False, True, True),
        (True, False, False),
    ]
    for global_prd, manifest_prd, expected in cases:
        composed = _compose_with_grants(global_prd=global_prd, manifest_prd=manifest_prd)
        vols = _kube_volumes(composed)
        mounts = _kube_mounts(composed)
        msg = f"global={global_prd} manifest={manifest_prd}"
        assert ("kubeconfig-prd-write" in vols) is expected, msg
        assert ("kubeconfig-prd-write" in mounts) is expected, msg
        assert "kubeconfig" in vols, msg
        assert ("config-prd-write" in _env_kube_files(composed)) is expected, msg


def test_kube_overlay_precedes_the_kubeconfig_projections() -> None:
    # slice 127 (#397), the correctness crux: the kubelet mounts in declaration order, so the fresh
    # `home-kube` emptyDir has to be mounted BEFORE the per-file kubeconfig subPath mounts that land
    # inside it. Mounted after, each projection would land on the fleet-shared home and leave the
    # root-owned zero-byte stub the defect is made of.
    composed = _compose_with_grants(manifest_dev=True, manifest_prd=True)
    order = [m["name"] for m in composed.pod["spec"]["containers"][0]["volumeMounts"]]
    for projection in ("kubeconfig", "kubeconfig-dev-write", "kubeconfig-prd-write"):
        assert order.index("home-kube") < order.index(projection), projection


def test_worker_entries_match_the_projection_independently() -> None:
    # TS-01-06: each grant resolves independently, and what the worker is told is the very list
    # the pod mounts — the D085 property that the two cannot disagree.
    composed = _compose_with_grants(manifest_dev=True, manifest_prd=False)
    vols = _kube_volumes(composed)
    assert "kubeconfig-dev-write" in vols
    assert "kubeconfig-prd-write" not in vols
    assert _env_kube_files(composed) == ["config", "config-dev-write"]
    # each entry carries the deployment's own description of the file, verbatim
    assert (
        _env_json(composed)["kubeconfigs"][1]["description"] == "an elevated dev-write kubeconfig"
    )


def test_a_deployment_declaring_no_kubeconfigs_projects_and_requires_none() -> None:
    # Slice 202: the controller declares no cluster of its own. A config with no `kubeconfigs`
    # composes against a catalog holding no kubeconfig key at all — nothing is required of it —
    # and the pod carries no kubeconfig volume or mount, so the worker is told about none.
    config = {k: v for k, v in SAMPLE_CONFIG.items() if k != "kubeconfigs"}
    keys = [k for k in SAMPLE_CATALOG_KEYS if not k.startswith("kubeconfig")]
    composed = _compose_manifest(
        SAMPLE_MANIFEST, config_dict=config, catalog=fake_secret_catalog(keys)
    )
    assert [v for v in _kube_volumes(composed) if v.startswith("kubeconfig")] == []
    assert [m for m in _kube_mounts(composed) if m.startswith("kubeconfig")] == []
    assert _env_json(composed)["kubeconfigs"] == []


def test_a_grant_the_deployment_does_not_declare_is_refused_with_the_declared_names() -> None:
    # Ruling D1: grant names are the deployment's, so a manifest naming one it does not declare —
    # a typo, or a key retired by a deployment that renamed its grants — is refused as a manifest
    # fault that tells the operator what they MAY say.
    manifest = {**SAMPLE_MANIFEST, "capabilities": {"github": "rw", "kubeEdgeWrite": True}}
    with pytest.raises(ManifestInvalid) as exc:
        _compose_manifest(manifest)
    message = str(exc.value)
    assert "kubeEdgeWrite" in message
    assert "kubeDevWrite, kubePrdWrite" in message


def test_a_grant_name_is_whatever_the_deployment_calls_it() -> None:
    # Ruling D1's other half: nothing in the controller knows the name `kubePrdWrite` — a
    # deployment that calls its grant something else gates the same file on that name.
    entries = [
        {**entry, "grant": {**entry["grant"], "name": "edgeWrite"}} if entry.get("grant") else entry
        for entry in SAMPLE_CONFIG["kubeconfigs"][:2]
    ]
    config = {**SAMPLE_CONFIG, "kubeconfigs": entries}
    manifest = {**SAMPLE_MANIFEST, "capabilities": {"github": "rw", "edgeWrite": True}}
    composed = _compose_manifest(manifest, config_dict=config)
    assert "kubeconfig-dev-write" in _kube_volumes(composed)
    assert _env_kube_files(composed) == ["config", "config-dev-write"]


def test_kubeconfig_projection_leaves_env_var_catalog_refs_intact() -> None:
    # TS-01-09: the file projection is additive — the existing secretKeyRef env-var catalog
    # projection (GH_TOKEN, named secrets, control token) is unchanged.
    composed = _compose()
    env = {e["name"]: e for e in composed.pod["spec"]["containers"][0]["env"]}
    assert env["GH_TOKEN"]["valueFrom"]["secretKeyRef"] == {
        "name": "kubecoder-secret-catalog",
        "key": "github-rw",
    }
    assert env["OPENAI_API_KEY"]["valueFrom"]["secretKeyRef"] == {
        "name": "kubecoder-secret-catalog",
        "key": "openai-api-key",
    }
    assert env["KUBECODER_CONTROL_TOKEN"]["valueFrom"]["secretKeyRef"] == {
        "name": f"{ENV_ID}-control",
        "key": "controlToken",
    }


# --- HTTPS edge-offload front Services (slice 026, D086; TS-01 / TS-02) -----------------


def _offloaded_manifest(ports):
    return {**SAMPLE_MANIFEST, "ports": ports}


def test_front_service_composition_for_offloaded_port() -> None:
    # TS-01-01: one offloaded http port → one ClusterIP front Service with EXACTLY three nginx
    # annotations, the env-pod selector, the TCP spec.ports entry, and the two D046 labels plus
    # the front-service marker.
    composed = _compose_manifest(
        _offloaded_manifest([{"name": "web", "port": 5000, "type": "http", "sslOffload": True}])
    )
    assert len(composed.front_services) == 1
    front = composed.front_services[0]

    assert front["kind"] == "Service"
    assert front["spec"]["type"] == "ClusterIP"
    assert front["metadata"]["name"] == naming.front_service_name(ENV_ID, "web")
    assert front["metadata"]["namespace"] == "kubecoder-prd"

    # Exactly the three annotations — no is-public, no dns.webathome.org/hostname.
    assert front["metadata"]["annotations"] == {
        "nginx.webathome.org/server-name": f"web.{ENV_ID}.home",
        "nginx.webathome.org/enable-ssl": "yes",
        "nginx.webathome.org/target-port": "5000",  # the port number AS A STRING
    }
    # server-name == the shared offload host helper (cert/routing can't drift from the URL).
    assert front["metadata"]["annotations"][
        "nginx.webathome.org/server-name"
    ] == naming.offload_host(ENV_ID, "web", dns_suffix="home")

    # Labels: both D046 labels PLUS the marker carrying the port name.
    assert front["metadata"]["labels"] == {
        LABEL_MANAGED_BY: "kubecoder",
        LABEL_ENV_ID: ENV_ID,
        LABEL_FRONT_SERVICE: "web",
    }
    # Selector == the env pod (same as the main Service).
    assert front["spec"]["selector"] == env_labels(ENV_ID)
    # One TCP spec.ports entry exposing the port number, plain-HTTP upstream.
    assert front["spec"]["ports"] == [
        {"name": "http", "port": 5000, "targetPort": 5000, "protocol": "TCP"}
    ]


def test_no_front_service_for_non_offloaded_ports() -> None:
    # TS-01-02: a non-offloaded http port and an env whose ports never opt into offload produce
    # no front Service at all (front_services empty).
    composed = _compose_manifest(
        _offloaded_manifest(
            [
                {"name": "web", "port": 5000, "type": "http"},  # http, NOT offloaded
                {"name": "raw", "port": 6000, "type": "tcp"},
            ]
        )
    )
    assert composed.front_services == []
    # SAMPLE_MANIFEST itself (its one http port is not offloaded) also yields none.
    assert _compose().front_services == []


def test_two_offloaded_ports_yield_two_distinct_front_services() -> None:
    # TS-01-03: two distinct offloaded http ports → two front Services, one per port, with
    # distinct object names and distinct server-name/target-port (one server-name ↔ one
    # target-port each, D086).
    composed = _compose_manifest(
        _offloaded_manifest(
            [
                {"name": "web", "port": 5000, "type": "http", "sslOffload": True},
                {"name": "api", "port": 8080, "type": "http", "sslOffload": True},
            ]
        )
    )
    assert len(composed.front_services) == 2
    by_marker = {s["metadata"]["labels"][LABEL_FRONT_SERVICE]: s for s in composed.front_services}
    assert set(by_marker) == {"web", "api"}
    # Distinct object names.
    names = {s["metadata"]["name"] for s in composed.front_services}
    assert len(names) == 2
    # Distinct server-name / target-port per port.
    assert by_marker["web"]["metadata"]["annotations"]["nginx.webathome.org/server-name"] == (
        f"web.{ENV_ID}.home"
    )
    assert by_marker["web"]["metadata"]["annotations"]["nginx.webathome.org/target-port"] == "5000"
    assert by_marker["api"]["metadata"]["annotations"]["nginx.webathome.org/server-name"] == (
        f"api.{ENV_ID}.home"
    )
    assert by_marker["api"]["metadata"]["annotations"]["nginx.webathome.org/target-port"] == "8080"


def test_offload_does_not_alter_main_service_or_pod() -> None:
    # TS-02-01 (CT-03): an offloaded port is STILL an entry on the main LB Service and STILL a
    # container port on the dev container; the main Service's annotations stay only the
    # dns.webathome.org/hostname.
    composed = _compose_manifest(
        _offloaded_manifest([{"name": "web", "port": 5000, "type": "http", "sslOffload": True}])
    )
    main = composed.service
    assert main is not None and main["spec"]["type"] == "LoadBalancer"
    main_ports = {p["name"]: p for p in main["spec"]["ports"]}
    assert "web" in main_ports  # the offloaded port is still on the main LB Service
    assert main_ports["web"] == {
        "name": "web",
        "port": 5000,
        "targetPort": 5000,
        "protocol": "TCP",
    }
    assert main["metadata"]["annotations"] == {"dns.webathome.org/hostname": f"{ENV_ID}.home"}

    dev = composed.pod["spec"]["containers"][0]
    container_ports = {p["name"]: p for p in dev["ports"]}
    assert container_ports["web"]["containerPort"] == 5000


# --- without an HTTPS proxy the worker ends the HTTPS of an offloaded port ----------------


_NO_PROXY = {
    "with a DNS suffix": {"dnsSuffix": "envs.example.com"},
    "without one": {},
    "annotations without a suffix": {"frontServiceAnnotations": {"example.com/ssl": "yes"}},
}


@pytest.mark.parametrize("exposure", _NO_PROXY.values(), ids=_NO_PROXY.keys())
def test_without_an_https_proxy_an_offloaded_port_leads_to_the_worker(exposure: dict) -> None:
    # The env's Service leads each such port to a number of its own, and the env's file says which
    # is whose. The program keeps its number, where the front Service goes on leading, and a port
    # that doesn't ask for HTTPS leads to its program as ever.
    composed = _compose_manifest(
        _offloaded_manifest(
            [
                {"name": "web", "port": 5000, "type": "http", "sslOffload": True},
                {"name": "raw", "port": 6000, "type": "http"},
                {"name": "api", "port": 8080, "type": "http", "sslOffload": True},
            ]
        ),
        config_dict={**SAMPLE_CONFIG, "exposure": exposure},
    )
    first, second = HTTPS_PORTS[0], HTTPS_PORTS[1]

    service = {p["name"]: p for p in composed.service["spec"]["ports"]}
    assert service["web"] == {
        "name": "web",
        "port": 5000,
        "targetPort": first,
        "protocol": "TCP",
    }
    assert (service["api"]["port"], service["api"]["targetPort"]) == (8080, second)
    assert (service["raw"]["port"], service["raw"]["targetPort"]) == (6000, 6000)

    env_json = json.loads(composed.config_map("192.0.2.37")["data"]["env.json"])
    assert env_json["httpsPorts"] == [
        {"port": 5000, "podPort": first},
        {"port": 8080, "podPort": second},
    ]
    assert [(p["name"], p["port"]) for p in env_json["ports"]] == [
        ("web", 5000),
        ("raw", 6000),
        ("api", 8080),
    ]

    container_ports = composed.pod["spec"]["containers"][0]["ports"]
    assert [p["containerPort"] for p in container_ports] == [
        CONTROL_PORT,
        first,
        second,
        5000,
        6000,
        8080,
    ]
    fronts = [s["spec"]["ports"][0] for s in composed.front_services]
    assert [(p["port"], p["targetPort"]) for p in fronts] == [(5000, 5000), (8080, 8080)]


def test_a_udp_port_on_an_offloaded_ports_number_leads_to_its_program() -> None:
    # A number can be declared once for each protocol, and the worker listens on TCP alone.
    composed = _compose_manifest(
        _offloaded_manifest(
            [
                {"name": "web", "port": 5000, "type": "http", "sslOffload": True},
                {"name": "media", "port": 5000, "type": "udp"},
            ]
        ),
        config_dict={**SAMPLE_CONFIG, "exposure": {}},
    )
    service = {p["name"]: p for p in composed.service["spec"]["ports"]}
    assert (service["web"]["targetPort"], service["web"]["protocol"]) == (HTTPS_PORTS[0], "TCP")
    assert (service["media"]["targetPort"], service["media"]["protocol"]) == (5000, "UDP")


def test_with_an_https_proxy_the_worker_ends_no_https() -> None:
    # SAMPLE_CONFIG has the proxy: the pod, its Service and its file are as without the setting.
    offloaded = {"name": "web", "port": 5000, "type": "http", "sslOffload": True}
    composed = _compose_manifest(_offloaded_manifest([offloaded]))
    plain = _compose_manifest(_offloaded_manifest([{**offloaded, "sslOffload": False}]))

    assert composed.service == plain.service
    assert composed.pod == plain.pod
    assert json.loads(composed.config_map(None)["data"]["env.json"])["httpsPorts"] == []


def _asking_for_https(count: int) -> dict:
    return _offloaded_manifest(
        [
            {"name": f"web-{i}", "port": 5000 + i, "type": "http", "sslOffload": True}
            for i in range(count)
        ]
    )


def test_as_many_offloaded_ports_as_there_are_numbers_for_are_composed() -> None:
    composed = _compose_manifest(
        _asking_for_https(len(HTTPS_PORTS)), config_dict={**SAMPLE_CONFIG, "exposure": {}}
    )
    leads_to = {
        p["targetPort"] for p in composed.service["spec"]["ports"] if p["name"].startswith("web-")
    }
    assert leads_to == set(HTTPS_PORTS)


def test_more_offloaded_ports_than_there_are_numbers_for_are_refused() -> None:
    # The message says how many fit. An HTTPS proxy needs no number of the worker's, so there any
    # number of them composes.
    one_too_many = _asking_for_https(len(HTTPS_PORTS) + 1)
    with pytest.raises(ManifestInvalid, match="^41 ports set sslOffload, .* has room for 40$"):
        _compose_manifest(one_too_many, config_dict={**SAMPLE_CONFIG, "exposure": {}})
    assert len(_compose_manifest(one_too_many).front_services) == len(HTTPS_PORTS) + 1


# --- slice 069: the Samba /work sidecar (D139, CT-01/CT-02/RE-01) -----------------------


def _compose_samba(manifest_dict=None):
    """Compose against SAMPLE_CONFIG augmented with the samba block (D139). SAMPLE_CONFIG itself
    stays samba-less (conftest §1a decision); samba tests opt in through this helper. Defaults to
    SAMPLE_MANIFEST; pass a manifest dict for the port-less / collision cases."""
    config = ControllerConfig.model_validate({**SAMPLE_CONFIG, "samba": SAMBA_CONFIG_BLOCK})
    manifest = Manifest.model_validate(
        manifest_dict if manifest_dict is not None else SAMPLE_MANIFEST
    )
    composer = PodComposer(config, "kubecoder-prd", fake_secret_catalog(), SAMPLE_DEPLOYMENT_ID)
    return composer.compose(
        ENV_ID,
        "pvginkel/DesignAssistant",
        manifest,
        "control-tok",
        f"{ENV_ID}.self-tok",
        "checksum-key",
        None,
        catalog_names=composer.catalog_names(),
    )


def test_samba_sidecar_native_and_root() -> None:
    # TS-02-01 (CT-01): a config WITH samba composes an init container named 'samba' — a native
    # sidecar (restartPolicy: Always) running as root (runAsUser: 0), carrying the config image.
    sidecar = _sidecar(_compose_samba(), "samba")
    assert sidecar["image"] == SAMBA_CONFIG_BLOCK["image"]
    assert sidecar["restartPolicy"] == "Always"
    assert sidecar["securityContext"] == {"runAsUser": 0}


def test_samba_sidecar_mounts_work_rw_and_configmap_subpaths() -> None:
    # TS-02-02: the samba sidecar mounts /work read-write (no readOnly key) plus the two ConfigMap
    # subPath files — smb.conf -> /etc/samba/smb.conf and 00-make-users.sh ->
    # /docker-entrypoint-init.d/00-make-users.sh — both readOnly, both off the samba-config volume.
    sidecar = _sidecar(_compose_samba(), "samba")
    mounts = {m["mountPath"]: m for m in sidecar["volumeMounts"]}
    work = mounts["/work"]
    assert work["name"] == "work"
    assert "readOnly" not in work  # read-write
    assert mounts["/etc/samba/smb.conf"] == {
        "name": "samba-config",
        "mountPath": "/etc/samba/smb.conf",
        "subPath": "smb.conf",
        "readOnly": True,
    }
    assert mounts["/docker-entrypoint-init.d/00-make-users.sh"] == {
        "name": "samba-config",
        "mountPath": "/docker-entrypoint-init.d/00-make-users.sh",
        "subPath": "00-make-users.sh",
        "readOnly": True,
    }


def test_samba_sidecar_isolated_mount_set() -> None:
    # TS-02-03 (CT-01 crux): the samba sidecar's mount-name set is EXACTLY {work, samba-config} plus
    # the shared-repo overmounts inside /work (slice 127) — NO home base / home-* overlay, NO
    # kubeconfig, NO shared /tmp or /run/user, NO state/worker/env-config. This is the structural
    # /work-only confinement of an smbd compromise, re-asserted with a shared repo declared so the
    # exact set cannot pass vacuously against a manifest that composes no overmount at all.
    slug = repo_slug(_SHARED["url"], "github.com")
    sidecar = _sidecar(_compose_samba({**SAMPLE_MANIFEST, "repos": [_SHARED]}), "samba")
    names = {m["name"] for m in sidecar["volumeMounts"]}
    assert names == {"work", "samba-config", f"sharedrepo-{slug}"}
    assert not any(n.startswith("home") for n in names)  # no home base and no home-* overlay
    # no worker/env-config/state/etc-claude-code AND no run-kubecoder (parity-only, slice 119)
    assert names.isdisjoint(_NON_PARITY_BASE_MOUNTS)
    assert names.isdisjoint(_SHARED_RUNTIME_MOUNTS)  # no shared /tmp or /run/user
    assert "kubeconfig" not in names


def test_samba_sidecar_envfrom_only_credential_no_env() -> None:
    # TS-02-04: the credential is projected by reference via envFrom.secretRef at the dedicated
    # samba Secret (that entry ONLY), and the sidecar carries NO explicit env list (no HOME/TZ/
    # catalog secretKeyRef).
    sidecar = _sidecar(_compose_samba(), "samba")
    assert sidecar["envFrom"] == [{"secretRef": {"name": SAMBA_CONFIG_BLOCK["credentialSecret"]}}]
    assert "env" not in sidecar


def test_samba_sidecar_container_port_445() -> None:
    # TS-02-05: the sidecar declares exactly one containerPort — 445 named 'samba' — for parity
    # with the Service port; no NetBIOS ports.
    sidecar = _sidecar(_compose_samba(), "samba")
    assert sidecar["ports"] == [{"containerPort": 445, "name": "samba"}]


def test_samba_sidecar_resources_from_config_with_zeroed_request() -> None:
    # TS-02-06: the config's limits pass through verbatim (limits.memory present), and the composer
    # books samba's memory request at 0 like every other composed container (D124) — samba's config
    # block is limits-only, so it takes the zeroing branch.
    sidecar = _sidecar(_compose_samba(), "samba")
    assert sidecar["resources"] == {
        **SAMBA_CONFIG_BLOCK["resources"],
        "requests": {"memory": "0"},
    }


def test_samba_appended_before_the_run_to_completion_inits() -> None:
    # TS-02-07 (CT-01): samba is appended AFTER the service/tool sidecars and immediately BEFORE
    # the two run-to-completion inits, home-seed staying the last init container. SAMPLE_MANIFEST
    # selects minio + postgres.
    init_names = [c["name"] for c in _compose_samba().pod["spec"]["initContainers"]]
    assert init_names[-3:] == ["samba", "policy-render", "home-seed"]
    assert set(init_names) == {"minio", "postgres", "samba", "policy-render", "home-seed"}
    assert init_names.index("samba") > init_names.index("minio")
    assert init_names.index("samba") > init_names.index("postgres")


def test_samba_config_volume_defaultmode() -> None:
    # TS-02-08: a pod volume named 'samba-config' is a configMap volume pointing at the configured
    # ConfigMap with defaultMode 0o755 (= decimal 493) — the executable-init-script mode.
    vols = {v["name"]: v for v in _compose_samba().pod["spec"]["volumes"]}
    assert vols["samba-config"] == {
        "name": "samba-config",
        "configMap": {"name": SAMBA_CONFIG_BLOCK["configMap"], "defaultMode": 0o755},
    }
    assert vols["samba-config"]["configMap"]["defaultMode"] == 493  # 0o755, executable


def test_samba_service_port_445() -> None:
    # TS-03-01: a config WITH samba (against a manifest with app + service ports) adds a Service
    # port named 'samba' — 445/TCP, targetPort 445 — additive to the existing ports, and emits no
    # legacy NetBIOS 137/138/139 ports.
    composed = _compose_samba()
    ports = {p["name"]: p for p in composed.service["spec"]["ports"]}
    assert ports["samba"] == {
        "name": "samba",
        "port": 445,
        "targetPort": 445,
        "protocol": "TCP",
    }
    port_numbers = {p["port"] for p in composed.service["spec"]["ports"]}
    assert port_numbers.isdisjoint({137, 138, 139})
    assert "web" in ports  # app port still present
    assert "minio-9000" in ports  # opted-in service port still present


def test_samba_port_makes_portless_env_get_service() -> None:
    # TS-03-02 (FR-3): a port-less env (no app ports, no exposed service ports) WITH samba now gets
    # a Service — carrying JUST the samba port, with the DNS annotation still attached. Contrast
    # test_no_ports_yields_no_service, which is the samba-absent port-less case.
    composed = _compose_samba({"cwd": "Animals", "capabilities": {"github": "rw"}})
    assert composed.service is not None
    assert composed.service["spec"]["ports"] == [
        {"name": "samba", "port": 445, "targetPort": 445, "protocol": "TCP"}
    ]
    assert (
        composed.service["metadata"]["annotations"]["dns.webathome.org/hostname"]
        == f"{ENV_ID}.home"
    )


def test_samba_port_name_collision_rejected() -> None:
    # TS-03-03: an app port literally named 'samba' plus samba config collides with the infra port
    # name — _reject_colliding_service_ports (run in _service, which compose() evaluates before
    # _pod) raises ManifestInvalid, failing the whole compose cleanly.
    manifest = {**SAMPLE_MANIFEST, "ports": [{"name": "samba", "port": 5000, "type": "tcp"}]}
    with pytest.raises(ManifestInvalid):
        _compose_samba(manifest)


def test_samba_tool_name_collision_rejected() -> None:
    # CT-04: an inline tool named 'samba' with samba ENABLED collides with the controller-emitted
    # samba init-container name — _reject_reserved_tool_names raises ManifestInvalid rather than
    # composing two init containers named 'samba' (which the apiserver would reject opaquely).
    manifest = {**SAMPLE_MANIFEST, "tools": [{**_TOOL, "name": "samba"}]}
    with pytest.raises(ManifestInvalid):
        _compose_samba(manifest)


def test_samba_tool_name_accepted_when_samba_absent() -> None:
    # CT-04 (no over-reject): 'samba' is reserved ONLY when samba is enabled. With the stock
    # samba-less SAMPLE_CONFIG no 'samba' init container is emitted, so an inline tool named 'samba'
    # composes cleanly and yields a sidecar named 'samba'.
    composed = _compose_manifest({**SAMPLE_MANIFEST, "tools": [{**_TOOL, "name": "samba"}]})
    init_names = {c["name"] for c in composed.pod["spec"]["initContainers"]}
    assert "samba" in init_names


def test_no_samba_when_absent() -> None:
    # TS-04-01/02 (RE-01): the stock samba-less SAMPLE_CONFIG composes NO samba init container, NO
    # samba Service port, and NO samba-config volume — composition is unchanged.
    composed = _compose()
    init_names = {c["name"] for c in composed.pod["spec"]["initContainers"]}
    assert "samba" not in init_names
    assert init_names == {"minio", "postgres", "policy-render", "home-seed"}
    port_names = {p["name"] for p in composed.service["spec"]["ports"]}
    assert "samba" not in port_names
    vol_names = {v["name"] for v in composed.pod["spec"]["volumes"]}
    assert "samba-config" not in vol_names


# --- slice 140: the image builder (R1-R4, R16, R32) --------------------------------------
#
# The two-key switch: the chart block says the deployment CAN build, the manifest key says this
# environment DOES. Every assertion below is written against one half or the other so neither can
# quietly become the whole gate.

_BUILDER_MANIFEST = {**SAMPLE_MANIFEST, "imageBuilder": True}
_BUILDER_SOCKET_VOLUME = f"execsock-{IMAGE_BUILDER_CONTAINER_NAME}"


def _builder_config_dict() -> dict:
    return {**SAMPLE_CONFIG, "kaniko": IMAGE_BUILDER_CONFIG_BLOCK}


def _compose_builder(manifest_dict=None):
    """Compose an environment that gets a builder: SAMPLE_CONFIG + the chart block, against a
    manifest that opts in. Both halves, because either alone composes nothing."""
    return _compose_manifest(
        manifest_dict if manifest_dict is not None else _BUILDER_MANIFEST,
        config_dict=_builder_config_dict(),
    )


def test_image_builder_sidecar_native_root_image_and_daemon_argv() -> None:
    # R1/R2a/R12/R53: a native sidecar (restartPolicy: Always) named 'kaniko', running as root,
    # carrying the chart's image and no imagePullPolicy (D274). Its command is kanikod out of the
    # worker ImageVolume, the socket it binds, then the chart's executor flags VERBATIM and in
    # order — the literals the chart and the worker both have to agree on.
    sidecar = _sidecar(_compose_builder(), IMAGE_BUILDER_CONTAINER_NAME)
    assert sidecar["image"] == IMAGE_BUILDER_CONFIG_BLOCK["image"]
    assert sidecar["restartPolicy"] == "Always"
    assert sidecar["securityContext"] == {"runAsUser": 0}
    assert "imagePullPolicy" not in sidecar
    assert sidecar["command"] == [
        "/kubecoderenvtools/bin/kanikod",
        "/kubecoderenvtools/var/exec.sock",
        *IMAGE_BUILDER_CONFIG_BLOCK["executorFlags"],
    ]


def test_image_builder_is_not_a_tool_and_not_reachable_by_cexec() -> None:
    # R1/V01/V50: the builder is controller-composed infrastructure in the samba style — in neither
    # catalog. It carries no tool-activation entry, and ``cexec`` refuses a target with no socket on
    # that channel, so `cexec kaniko` names no reachable container. The interface card #433 reported
    # against ceased to exist.
    composed = _compose_builder()
    assert IMAGE_BUILDER_CONTAINER_NAME not in _activation_map(composed)


def test_image_builder_mount_set_is_exactly_two_and_holds_no_work() -> None:
    # R2, the crux: the builder's mount-name set is EXACTLY {worker, execsock-kaniko} — and the
    # absence of everything else is the requirement, not an omission. Re-asserted with a shared repo
    # declared, so the exact set cannot pass vacuously against a manifest composing no overmount.
    # No /work at ANY path is what makes card #438 structurally impossible: the work dataset is not
    # in this container's mount namespace, so no RUN step can reach it.
    sidecar = _sidecar(
        _compose_builder({**_BUILDER_MANIFEST, "repos": [_SHARED]}),
        IMAGE_BUILDER_CONTAINER_NAME,
    )
    mounts = _mounts_map(sidecar)
    assert set(mounts) == {WORKER_VOLUME_NAME, _BUILDER_SOCKET_VOLUME}
    assert mounts[WORKER_VOLUME_NAME] == "/kubecoderenvtools/bin"
    assert mounts[_BUILDER_SOCKET_VOLUME] == "/kubecoderenvtools/var"
    assert not any(path == "/work" or path.startswith("/work/") for path in mounts.values())
    assert not any(name.startswith("home") for name in mounts)  # no home base, no home-* overlay
    assert set(mounts).isdisjoint(_SHARED_RUNTIME_MOUNTS)  # no shared /tmp or /run/user
    # no env-config/state/etc-claude-code/vsix: the builder is not a parity sidecar
    assert set(mounts).isdisjoint(_NON_PARITY_SIDECAR_MOUNTS)
    assert "kubeconfig" not in mounts
    # the ImageVolume is read-only; the socket emptyDir is not (the daemon binds into it)
    worker_mount = next(m for m in sidecar["volumeMounts"] if m["name"] == WORKER_VOLUME_NAME)
    socket_mount = next(m for m in sidecar["volumeMounts"] if m["name"] == _BUILDER_SOCKET_VOLUME)
    assert worker_mount["readOnly"] is True
    assert "readOnly" not in socket_mount


def test_image_builder_carries_no_env_and_nothing_else() -> None:
    # R2/V02's other isolation half — "no kubeconfig, no catalog secret". The exact-mount-set
    # assertion above cannot reach it by construction: the catalog secret, the control token and the
    # env-self token arrive as `env` entries with a secretKeyRef, never as mounts. The builder is a
    # from-scratch dict, so the pin is its whole key set — it carries no `env` list at all, and
    # nothing (a secret ref, the platform block) can be added to it unnoticed.
    sidecar = _sidecar(_compose_builder(), IMAGE_BUILDER_CONTAINER_NAME)
    assert set(sidecar) == {
        "name",
        "image",
        "restartPolicy",
        "securityContext",
        "command",
        "workingDir",
        "volumeMounts",
        "resources",
    }


def test_image_builder_working_dir_is_one_of_its_own_mounts_and_not_kaniko() -> None:
    # R3: unpinned, the executor's --cleanup deletes the daemon's inherited cwd and every later
    # spawn fails. The pin must therefore be a MOUNT path (kaniko ignore-lists what it reads out of
    # /proc/self/mountinfo), and deliberately NOT /kaniko — kaniko writes its own Dockerfile there
    # on every build. Asserted as a property of the composed mounts, not as a second literal.
    sidecar = _sidecar(_compose_builder(), IMAGE_BUILDER_CONTAINER_NAME)
    assert sidecar["workingDir"] in set(_mounts_map(sidecar).values())
    assert not sidecar["workingDir"].startswith("/kaniko")


def test_image_builder_socket_volume_is_dedicated_and_reaches_the_dev_container() -> None:
    # R2/R16: the socket rides a DEDICATED emptyDir holding nothing else — mounted at
    # /kubecoderenvtools/var in the builder and at an ordinary /run literal in the dev container,
    # which is what gates the nonstandard prefix to the builder. The two mounts are the same volume,
    # so the bind path and the client path name ONE file, and exactly two containers hold it.
    composed = _compose_builder()
    assert _vols(composed)[_BUILDER_SOCKET_VOLUME] == {
        "name": _BUILDER_SOCKET_VOLUME,
        "emptyDir": {},
    }
    assert _dev_mounts(composed)[_BUILDER_SOCKET_VOLUME] == "/run/kubecoder-exec/kaniko"
    bind = _sidecar(composed, IMAGE_BUILDER_CONTAINER_NAME)["command"][1]
    assert bind == "/kubecoderenvtools/var/exec.sock"
    holders = {
        c["name"]
        for c in composed.pod["spec"]["initContainers"] + composed.pod["spec"]["containers"]
        if any(m["name"] == _BUILDER_SOCKET_VOLUME for m in c.get("volumeMounts", []))
    }
    assert holders == {IMAGE_BUILDER_CONTAINER_NAME, "dev"}


def test_image_builder_socket_env_var_names_the_dev_side_path() -> None:
    # R16: the client's discovery variable is COMPOSED, not inferred — it carries the socket as the
    # DEV container sees it (under its own /run mount), not the builder's bind path.
    composed = _compose_builder()
    env = {e["name"]: e.get("value") for e in composed.pod["spec"]["containers"][0]["env"]}
    dev_dir = _dev_mounts(composed)[_BUILDER_SOCKET_VOLUME]
    assert env[IMAGE_BUILDER_SOCKET_ENV_VAR] == f"{dev_dir}/exec.sock"


def test_image_builder_resources_from_config_with_zeroed_request() -> None:
    # The config's limits pass through verbatim and the composer books the memory request at 0 like
    # every other composed container (D124) — the block is limits-only, so it takes that branch.
    sidecar = _sidecar(_compose_builder(), IMAGE_BUILDER_CONTAINER_NAME)
    assert sidecar["resources"] == {
        **IMAGE_BUILDER_CONFIG_BLOCK["resources"],
        "requests": {"memory": "0"},
    }


def test_image_builder_appended_before_the_run_to_completion_inits() -> None:
    # home-seed stays the last init container, the policy render ahead of it; the builder lands
    # after the service/tool sidecars.
    init_names = [c["name"] for c in _compose_builder().pod["spec"]["initContainers"]]
    assert init_names[-3:] == [IMAGE_BUILDER_CONTAINER_NAME, "policy-render", "home-seed"]
    assert set(init_names) == {
        "minio",
        "postgres",
        IMAGE_BUILDER_CONTAINER_NAME,
        "policy-render",
        "home-seed",
    }


@pytest.mark.parametrize(
    ("config_dict", "manifest_dict", "why"),
    [
        (SAMPLE_CONFIG, _BUILDER_MANIFEST, "manifest opts in, deployment cannot build"),
        (None, SAMPLE_MANIFEST, "deployment can build, manifest did not opt in"),
        (SAMPLE_CONFIG, SAMPLE_MANIFEST, "neither half"),
    ],
)
def test_no_image_builder_unless_both_halves_are_present(
    config_dict, manifest_dict, why: str
) -> None:
    # R4/V32: either half alone is the same "no image builder" story as neither — no container, no
    # socket volume, no dev mount and no discovery variable, so the client says the environment has
    # none rather than dialing a socket nothing binds.
    composed = _compose_manifest(
        manifest_dict,
        config_dict=config_dict if config_dict is not None else _builder_config_dict(),
    )
    init_names = {c["name"] for c in composed.pod["spec"]["initContainers"]}
    assert IMAGE_BUILDER_CONTAINER_NAME not in init_names, why
    assert not any(v["name"].startswith("execsock-") for v in composed.pod["spec"]["volumes"]), why
    assert not any(name.startswith("execsock-") for name in _dev_mounts(composed)), why
    assert IMAGE_BUILDER_SOCKET_ENV_VAR not in _dev_env_names(composed), why
    assert (
        json.loads(composed.config_map(None)["data"]["env.json"]).get("imageBuilder") is not True
    ), why


def test_image_builder_worker_flag_follows_the_composed_builder() -> None:
    # R25's plumbing: the worker gates its rendered CLAUDE.md guidance off this flag, so it must be
    # true exactly where a builder container exists — never off the manifest key alone (the
    # negative half of that is the parametrized test above).
    env = json.loads(_compose_builder().config_map(None)["data"]["env.json"])
    assert env["imageBuilder"] is True


def test_image_builder_tool_name_collision_rejected_when_enabled() -> None:
    # CT-04, on samba's conditional footing: an inline tool named 'kaniko' in an environment that
    # composes the builder collides with the controller-emitted name — ManifestInvalid, rather than
    # two init containers named 'kaniko' rejected opaquely at apply.
    with pytest.raises(ManifestInvalid):
        _compose_builder({**_BUILDER_MANIFEST, "tools": [{**_TOOL, "name": "kaniko"}]})


def test_image_builder_tool_name_accepted_when_the_env_did_not_opt_in() -> None:
    # No over-reject: 'kaniko' is reserved only where the builder is composed. An env that did not
    # opt in — including one still carrying the retired selector, which now names nothing — may
    # still declare a tool of that name.
    composed = _compose_manifest(
        {**SAMPLE_MANIFEST, "tools": [{**_TOOL, "name": "kaniko"}]},
        config_dict=_builder_config_dict(),
    )
    assert IMAGE_BUILDER_CONTAINER_NAME in {
        c["name"] for c in composed.pod["spec"]["initContainers"]
    }


def test_a_tool_named_kaniko_is_not_an_image_builder() -> None:
    # The classification guard: 'kaniko' is only a reserved container name where the builder is
    # composed, so an env that did not opt in may carry a TOOL of that name — and that tool must
    # not be mistaken for a builder, or the worker would advertise a socket nothing binds.
    composed = _compose_manifest(
        {**SAMPLE_MANIFEST, "tools": [{**_TOOL, "name": "kaniko"}]},
        config_dict=_builder_config_dict(),
    )
    assert json.loads(composed.config_map(None)["data"]["env.json"]).get("imageBuilder") is not True
    assert not any(v["name"].startswith("execsock-") for v in composed.pod["spec"]["volumes"])
    assert IMAGE_BUILDER_SOCKET_ENV_VAR not in _dev_env_names(composed)


@pytest.mark.parametrize(
    ("compose", "why"),
    [
        (lambda: _compose_manifest(SAMPLE_MANIFEST), "the plain env"),
        (_compose_samba, "the samba env"),
        (_compose_builder, "the image-builder env"),
    ],
)
def test_composition_is_deterministic(compose, why: str) -> None:
    # Composition is a pure function of (config, manifest): the same inputs compose the same pod
    # and the same Service, every time. Every restart recomposes from scratch, so a composer that
    # varied run-to-run would recreate pods differing from the ones they replace for no reason —
    # and would make every composed-shape assertion in this suite flaky rather than false.
    first, second = compose(), compose()
    assert first.pod == second.pod, why
    assert first.service == second.service, why


# --- slice 058: shared-repo overmount + annotation + admission guard (TS-05, D122) -------

_SHARED = {"url": "https://github.com/netide/Thing.git", "path": "libs/thing", "shared": True}


def test_shared_repo_hostpath_and_overmount() -> None:
    # TS-05-01/02 (CT-05/CT-02, m4): a shared extra composes a 'sharedrepo-<slug>' hostPath volume
    # at <slug>/repos/<repo-slug> (a sibling of envs/, NOT under this env's folder) and a
    # dev-container overmount at /work/<path>; the composed hostPath equals the node form of
    # storage's shared_repo_dir for the same url (single-source slug, m4).
    composed = _compose_manifest({**SAMPLE_MANIFEST, "repos": [_SHARED]})
    vols = {v["name"]: v for v in composed.pod["spec"]["volumes"]}
    slug = repo_slug(_SHARED["url"], "github.com")  # netide-thing
    assert slug == "netide-thing"
    host_path = vols[f"sharedrepo-{slug}"]["hostPath"]["path"]
    assert host_path == f"/zpool-dev/pvginkel-designassistant/repos/{slug}"
    # producer/consumer join: the composed hostPath is the node form of storage's shared_repo_dir.
    assert host_path == f"/zpool-dev/{shared_repo_rel_path(ENV_ID, slug)}"
    # the dev container overmounts it at /work/<path>
    assert _dev_mounts(composed)[f"sharedrepo-{slug}"] == "/work/libs/thing"


def test_shared_repo_overmount_reaches_every_parity_sidecar() -> None:
    # slice 127 (#437): the overmount is not the dev container's alone — every tool/toolchain parity
    # sidecar (inline AND toolchain) carries the byte-identical mount, so `cexec <tool> ls
    # /work/libs/thing` lists the shared checkout instead of the empty dir the per-env work volume
    # holds at that path. It follows the sidecar's own /work mount, which is what makes it an
    # overmount rather than a shadowed one.
    composed = _compose_manifest(
        {**SAMPLE_MANIFEST, "repos": [_SHARED], "tools": [_TOOL_RENAMED, {"use": "esp-idf"}]}
    )
    slug = repo_slug(_SHARED["url"], "github.com")
    volume = f"sharedrepo-{slug}"
    dev = composed.pod["spec"]["containers"][0]
    expected = [m for m in dev["volumeMounts"] if m["name"] == volume]
    assert expected == [{"name": volume, "mountPath": "/work/libs/thing"}]
    for name in ("esp-idf-tool", "esp-idf"):
        mounts = _sidecar(composed, name)["volumeMounts"]
        assert [m for m in mounts if m["name"] == volume] == expected
        names = [m["name"] for m in mounts]
        assert names.index("work") < names.index(volume)


def test_shared_repo_overmount_reaches_the_samba_share() -> None:
    # slice 127 (#437): the same path over the Samba share resolves the shared checkout too — the
    # identical overmount, after samba's own /work mount, off the volume _volumes composes for every
    # container. The narrowed isolation this widens is re-asserted with a shared repo present in
    # test_samba_sidecar_isolated_mount_set.
    composed = _compose_samba({**SAMPLE_MANIFEST, "repos": [_SHARED]})
    volume = f"sharedrepo-{repo_slug(_SHARED['url'], 'github.com')}"
    assert volume in {v["name"] for v in composed.pod["spec"]["volumes"]}
    mounts = _sidecar(composed, "samba")["volumeMounts"]
    assert [m for m in mounts if m["name"] == volume] == [
        {"name": volume, "mountPath": "/work/libs/thing"}
    ]
    names = [m["name"] for m in mounts]
    assert names.index("work") < names.index(volume)


def test_no_shared_repos_no_volume_mount() -> None:
    # TS-05-05 (RE-01): an ordinary (non-shared) extra composes no sharedrepo-* volume/mount; it
    # still lands under work/ via the normal path (no overmount).
    ordinary = {"url": "https://github.com/netide/Thing.git", "path": "libs/thing"}
    composed = _compose_manifest({**SAMPLE_MANIFEST, "repos": [ordinary]})
    assert not any(v["name"].startswith("sharedrepo-") for v in composed.pod["spec"]["volumes"])
    assert not any(n.startswith("sharedrepo-") for n in _dev_mounts(composed))


def test_validate_shared_repos_rejects_unparseable_url() -> None:
    # TS-05-04 (CT-03): a non-github/SSH shared url is rejected at admission (ManifestInvalid).
    manifest = Manifest.model_validate(
        {
            **SAMPLE_MANIFEST,
            "repos": [{"url": "git@github.com:o/r.git", "path": "x", "shared": True}],
        }
    )
    with pytest.raises(ManifestInvalid):
        validate_shared_repos(manifest, ControllerConfig.model_validate(SAMPLE_CONFIG))


def test_validate_shared_repos_rejects_duplicate_slug() -> None:
    # TS-05-04 (CT-03): two shared repos deriving the same clone-pool slug are rejected. The
    # duplicate-PATH half this test used to carry moved down a layer into the contract's own
    # parse-time `repos[].path` uniqueness rule (slice 065, D134) — a manifest with two repos on one
    # path no longer parses, so it can no longer reach `validate_shared_repos` to be constructed.
    config = ControllerConfig.model_validate(SAMPLE_CONFIG)
    dup_slug = Manifest.model_validate(
        {
            **SAMPLE_MANIFEST,
            "repos": [
                {"url": "https://github.com/netide/Thing.git", "path": "one", "shared": True},
                {"url": "https://github.com/netide/Thing", "path": "two", "shared": True},
            ],
        }
    )
    with pytest.raises(ManifestInvalid, match="clone folder"):
        validate_shared_repos(dup_slug, config)


@pytest.mark.parametrize(
    "extra",
    [
        {**_SHARED, "path": "DesignAssistant"},
        {**_SHARED, "path": "DesignAssistant", "shared": False},
        {**_SHARED, "path": "DesignAssistant/"},
        {"url": "https://github.com/netide/DesignAssistant.git"},
    ],
    ids=["shared", "ordinary", "trailing-slash", "derived-path"],
)
def test_validate_primary_repo_path_rejects_the_primary_checkout_dir(extra: dict) -> None:
    # slice 130: an extra landing in the primary repo's own checkout dir is refused whether it is
    # shared (it would overmount the primary with another repo's clone) or ordinary (it would never
    # clone — clone-if-absent finds the primary's .git), whether the path is authored or derived
    # from the url, and whichever spelling names that directory ('DesignAssistant/' joins onto
    # /work/DesignAssistant just the same). The contract PARSES all of these — it validates `path`
    # as authored and never normalizes it — and the neighbouring shared-repo guard passes them: its
    # dedup compares the extras with each other.
    config = ControllerConfig.model_validate(SAMPLE_CONFIG)
    manifest = Manifest.model_validate({**SAMPLE_MANIFEST, "repos": [extra]})
    assert validate_shared_repos(manifest, config) is None
    with pytest.raises(ManifestInvalid, match="primary repo's checkout directory"):
        validate_primary_repo_path(manifest, "pvginkel/DesignAssistant")


def test_validate_primary_repo_path_allows_a_distinct_path() -> None:
    # slice 130: only the primary's OWN directory collides. A neighbouring path is not one; nor is
    # a different casing of its dir name (Linux paths are case-sensitive); nor is a nested checkout
    # under it, which is an explicitly supported authoring form.
    others = [
        {"url": "https://github.com/pvginkel/Alpha.git", "path": "designassistant"},
        {"url": "https://github.com/pvginkel/Beta.git", "path": "DesignAssistant/vendor"},
    ]
    manifest = Manifest.model_validate({**SAMPLE_MANIFEST, "repos": [_SHARED, *others]})
    assert validate_primary_repo_path(manifest, "pvginkel/DesignAssistant") is None


def test_compose_rejects_extra_on_the_primary_repo_path() -> None:
    # slice 130: the same refusal at the compose seam RESTART drives (there via a 422). It
    # fires before any builder, so the collision never reaches repo_dirs or the shared-repo mounts.
    with pytest.raises(ManifestInvalid, match="primary repo's checkout directory"):
        _compose_manifest({**SAMPLE_MANIFEST, "repos": [{**_SHARED, "path": "DesignAssistant"}]})


# --- RE-01: a bash toolchain's channel entry resolves to the defaults object -----------


def test_bash_toolchain_channel_entry_is_defaults_object() -> None:
    # TS-02-05 (RE-01): a manifest selecting the stock esp-idf bash toolchain (no new fields) → its
    # channel entry resolves to EXACTLY the defaults object.
    composed = _compose_manifest({**SAMPLE_MANIFEST, "tools": [{"use": "esp-idf"}]})
    assert _activation_map(composed) == {
        "esp-idf": {
            "execSocket": "/run/user/1000/cexec-esp-idf.sock",
            "skipParityChecks": False,
        }
    }


# --- slice 083: the deployment stamp on every env pod (D156) ----------------------------


def test_every_pod_carries_the_deployment_stamp() -> None:
    # TS-09-01 (CT-04): the composing controller's deployment id, verbatim (embedded space and all),
    # is the ONLY pod annotation — asserted on a manifest with a tool sidecar and a shared repo,
    # neither of which stamps anything of its own.
    composed = _compose_manifest({**SAMPLE_MANIFEST, "tools": [_TOOL], "repos": [_SHARED]})
    assert composed.pod["metadata"]["annotations"] == {
        DEPLOYMENT_ID_ANNOTATION: SAMPLE_DEPLOYMENT_ID
    }


def test_deployment_stamp_is_on_the_pod_only() -> None:
    # TS-09-03 (CT-04): the stamp goes on the POD — never through ``_meta`` (shared by every per-env
    # object), so no ConfigMap/Secret/Service/front Service carries it.
    composed = _compose_manifest(
        {
            **SAMPLE_MANIFEST,
            "ports": [{"name": "web", "port": 5000, "type": "http", "sslOffload": True}],
        }
    )
    others = [
        composed.config_map(None),
        composed.secret,
        composed.service,
        *composed.front_services,
    ]
    assert composed.front_services  # the offloaded port really composed a front Service
    for obj in others:
        assert DEPLOYMENT_ID_ANNOTATION not in (obj["metadata"].get("annotations") or {})


# --- slice 240: the overflow lease on an overflow start's pod --------------------------


def test_an_overflow_lease_is_annotated_on_the_pod_and_the_recovery_pod_alike() -> None:
    # V08: the lease is a pod annotation naming the timer, on whichever pod the bring-up applies —
    # the env's own composition or the recovery floor — and on no other per-env object.
    config = ControllerConfig.model_validate(SAMPLE_CONFIG)
    composer = PodComposer(config, "kubecoder-prd", fake_secret_catalog(), SAMPLE_DEPLOYMENT_ID)
    composed = composer.compose(
        ENV_ID,
        "pvginkel/DesignAssistant",
        Manifest.model_validate(SAMPLE_MANIFEST),
        "control-tok",
        f"{ENV_ID}.self-tok",
        "checksum-key",
        None,
        catalog_names=composer.catalog_names(),
        overflow_lease="t-nightly",
    )
    recovery = composer.compose_recovery(
        ENV_ID,
        "pvginkel/DesignAssistant",
        "control-tok",
        f"{ENV_ID}.self-tok",
        "checksum-key",
        None,
        overflow_lease="t-nightly",
    )
    for pod in (composed.pod, recovery.pod):
        assert pod["metadata"]["annotations"][OVERFLOW_LEASE_ANNOTATION] == "t-nightly"
    for obj in (composed.config_map(None), composed.secret):
        assert OVERFLOW_LEASE_ANNOTATION not in (obj["metadata"].get("annotations") or {})


# --- slice 095: the memory request is booked at 0 at composition (D124) -----------------


def _requests(container: dict) -> dict:
    return container["resources"]["requests"]


def test_dev_container_memory_request_zeroed() -> None:
    # The dev container reaches the pod spec by ``spec.containers`` (not ``initContainers``), and it
    # is limits-only in the corpus (as the chart is) — so it takes the ZEROING branch: the limit is
    # untouched and the scheduler-facing request is 0. Without this, Kubernetes' defaulting pass
    # mirrors the limit into the request and the pod books its full limit at schedule time (#209).
    dev = _compose().pod["spec"]["containers"][0]
    assert dev["resources"] == {"limits": {"memory": "8Gi"}, "requests": {"memory": "0"}}


def test_native_sidecar_memory_request_zeroed_and_explicit_request_preserved() -> None:
    # The two branches, on one really-composed pod, over the OTHER container list
    # (``initContainers``, where every native sidecar lives): postgres is limits-only → zeroed;
    # minio declares an explicit request → the author's value survives, never overwritten.
    composed = _compose()  # SAMPLE_MANIFEST selects both services
    assert _sidecar(composed, "postgres")["resources"] == {
        "limits": {"memory": "1Gi"},
        "requests": {"memory": "0"},
    }
    assert _sidecar(composed, "minio")["resources"] == {
        "limits": {"memory": "512Mi"},
        "requests": {"memory": "256Mi"},
    }


def test_explicit_dev_container_request_preserved() -> None:
    # The preserve branch on the dev container too: a profile whose mainContainer declares its own
    # memory request keeps it verbatim — an explicit request is a deliberate authoring choice.
    config_dict = copy.deepcopy(SAMPLE_CONFIG)
    config_dict["profiles"]["claude-dev"]["mainContainer"]["resources"] = {
        "limits": {"memory": "8Gi"},
        "requests": {"memory": "4Gi"},
    }
    dev = _compose_manifest(SAMPLE_MANIFEST, config_dict=config_dict).pod["spec"]["containers"][0]
    assert dev["resources"] == {"limits": {"memory": "8Gi"}, "requests": {"memory": "4Gi"}}


def test_container_without_resources_is_emitted_untouched() -> None:
    # A container with NO ``resources`` block at all (the run-to-completion home-seed init) is left
    # exactly as composed: no limit means Kubernetes has nothing to mirror into a request, so there
    # is nothing to zero — and the pass must not synthesize a resources block.
    home_seed = _sidecar(_compose(), "home-seed")
    assert "resources" not in home_seed
    assert home_seed["image"] == "registry:5000/kube-coder-dev:latest"  # still a valid container


def test_zeroing_is_memory_only() -> None:
    # The composer books memory at 0 and invents no other request: a cpu limit with no cpu request
    # stays request-less, so the scheduler books what the deployment chose rather than what
    # Kubernetes' limits→requests mirroring would.
    config_dict = copy.deepcopy(SAMPLE_CONFIG)
    config_dict["profiles"]["claude-dev"]["mainContainer"]["resources"] = {
        "limits": {"memory": "8Gi", "cpu": "2"}
    }
    dev = _compose_manifest(SAMPLE_MANIFEST, config_dict=config_dict).pod["spec"]["containers"][0]
    assert _requests(dev) == {"memory": "0"}  # exactly one key — no cpu request invented


def test_empty_requests_block_is_zeroed() -> None:
    # A `requests:` key with nothing under it declares NO memory request, so it takes the ZEROING
    # branch exactly as an absent key does. This shape is reachable, not theoretical: a bare
    # ``requests:`` line in the config YAML (or a Helm ``toYaml`` of an empty sub-key) parses to
    # None, and nothing validates it — ``mainContainer`` is a raw dict and the startup guard checks
    # only that a LIMIT is present. Skipping it would hand the container back to Kubernetes'
    # limits→requests mirroring and silently re-book its full limit (#209).
    config_dict = copy.deepcopy(SAMPLE_CONFIG)
    config_dict["profiles"]["claude-dev"]["mainContainer"]["resources"] = {
        "limits": {"memory": "8Gi"},
        "requests": None,
    }
    dev = _compose_manifest(SAMPLE_MANIFEST, config_dict=config_dict).pod["spec"]["containers"][0]
    assert dev["resources"] == {"limits": {"memory": "8Gi"}, "requests": {"memory": "0"}}


def test_malformed_requests_block_passes_through_untouched() -> None:
    # ``resources`` is an unvalidated raw dict, so a value that is neither a mapping nor empty is a
    # shape the composer cannot extend: it passes through exactly as authored (the pass does not
    # raise, and does not rewrite what it did not compose).
    config_dict = copy.deepcopy(SAMPLE_CONFIG)
    config_dict["profiles"]["claude-dev"]["mainContainer"]["resources"] = {
        "limits": {"memory": "8Gi"},
        "requests": "nonsense",
    }
    dev = _compose_manifest(SAMPLE_MANIFEST, config_dict=config_dict).pod["spec"]["containers"][0]
    assert dev["resources"] == {"limits": {"memory": "8Gi"}, "requests": "nonsense"}


def test_existing_requests_block_gains_memory_only() -> None:
    # A ``requests`` block that exists but carries no ``memory`` key: the memory request is added,
    # its sibling request keys are passed through untouched.
    config_dict = copy.deepcopy(SAMPLE_CONFIG)
    config_dict["profiles"]["claude-dev"]["mainContainer"]["resources"] = {
        "limits": {"memory": "8Gi", "cpu": "2"},
        "requests": {"cpu": "500m"},
    }
    dev = _compose_manifest(SAMPLE_MANIFEST, config_dict=config_dict).pod["spec"]["containers"][0]
    assert _requests(dev) == {"cpu": "500m", "memory": "0"}


def test_compose_never_mutates_the_config() -> None:
    # THE TRAP, and the only reliable detector of it: every builder SHALLOW-copies its container, so
    # a composed container's nested ``resources`` block is still the object living in the
    # ControllerConfig — and for the profile/service/toolchain raw dicts, in the very dict that
    # config was validated from (here a copy of SAMPLE_CONFIG; in production the parsed config YAML,
    # shared across every env and all four bring-up threads). An in-place zeroing would write an
    # EXPLICIT request back into the config, so every later compose would take the preserve branch
    # and silently stop zeroing — with a green suite. Compose TWICE and assert both halves: the
    # config (and its source dict) is byte-identical afterwards, and compose #2 still zeroes.
    raw = copy.deepcopy({**SAMPLE_CONFIG, "samba": SAMBA_CONFIG_BLOCK})
    before = copy.deepcopy(raw)
    config = ControllerConfig.model_validate(raw)
    manifest = Manifest.model_validate(
        {**SAMPLE_MANIFEST, "tools": [{"use": "esp-idf"}, _TOOL_RENAMED]}
    )
    composer = PodComposer(config, "kubecoder-prd", fake_secret_catalog(), SAMPLE_DEPLOYMENT_ID)
    first = composer.compose(
        ENV_ID,
        "pvginkel/DesignAssistant",
        manifest,
        "control-tok",
        f"{ENV_ID}.self-tok",
        "checksum-key",
        None,
        catalog_names=composer.catalog_names(),
    )
    second = composer.compose(
        ENV_ID,
        "pvginkel/DesignAssistant",
        manifest,
        "control-tok",
        f"{ENV_ID}.self-tok",
        "checksum-key",
        None,
        catalog_names=composer.catalog_names(),
    )
    # nothing the composer did not compose was touched — the config and its source dict alike
    assert raw == before
    assert config.profiles["claude-dev"].main_container["resources"] == {
        "limits": {"memory": "8Gi"}
    }
    assert config.services["postgres"].container["resources"] == {"limits": {"memory": "1Gi"}}
    assert config.toolchains["esp-idf"].container["resources"] == {"limits": {"memory": "2Gi"}}
    assert config.samba is not None
    assert config.samba.resources == {"limits": {"memory": "256Mi"}}
    # ...and the SECOND compose still takes the zeroing branch, for all four container kinds
    assert first.pod == second.pod
    assert _requests(second.pod["spec"]["containers"][0]) == {"memory": "0"}  # profile (dev)
    for name in ("postgres", "esp-idf", "esp-idf-tool", "samba"):
        assert _requests(_sidecar(second, name)) == {"memory": "0"}, name


# --- every catalog-backed manifest name REFUSES (slice 153: one validator, five names) ---------
#     Slice 099 made these five drop or substitute and start the environment anyway; slice 153
#     rips that whole family out. A dangling name now refuses the transition — a 422 on a running
#     env's restart, recovery mode on every cold path — and the seams read `str(exc)` as the text
#     the operator is shown, so each test asserts WHAT the refusal names, not merely that it fired.


def test_unknown_profile_refuses() -> None:
    # TS-CAT-01, restored by slice 153: a manifest naming a profile absent from config.profiles
    # refuses instead of composing on the configured default. The substitution is gone from the
    # compose half entirely, so the pod that was silently built on the wrong profile is never built.
    with pytest.raises(ManifestInvalid) as exc:
        _compose_manifest({**SAMPLE_MANIFEST, "profile": "ghost"})
    assert "ghost" in str(exc.value)


@pytest.mark.parametrize("entry", ["ghost", {"use": "ghost", "expose": [9000]}])
def test_unknown_service_refuses_in_either_authoring_form(entry) -> None:
    # TS-CAT-02, restored. A `services` entry naming no catalog service refuses in EITHER authoring
    # form — the bare name and the {use, expose} selector unwrap through the same walk, so a
    # validator that read only `manifest.services` as strings would pass the first and miss the
    # second.
    with pytest.raises(ManifestInvalid) as exc:
        _compose_manifest({**SAMPLE_MANIFEST, "services": [entry, "postgres"]})
    assert "ghost" in str(exc.value)
    assert "postgres" not in str(exc.value)  # the resolvable sibling is not implicated


def test_service_named_against_an_empty_catalog_refuses() -> None:
    # TS-CAT-03: `services` defaults to {} in the config — naming any service against an EMPTY
    # catalog refuses rather than crashing on a dereference.
    config_dict = copy.deepcopy(SAMPLE_CONFIG)
    config_dict["services"] = {}
    with pytest.raises(ManifestInvalid) as exc:
        _compose_manifest({**SAMPLE_MANIFEST, "services": ["postgres"]}, config_dict=config_dict)
    assert "postgres" in str(exc.value)


def test_a_service_whose_catalog_entry_declares_a_missing_key_refuses() -> None:
    # The half of R1 the manifest cannot see: the CATALOG entry — not the operator's file — declares
    # a key the live catalog does not hold. Slice 135 dropped the service whole for it; 153 refuses,
    # because a sidecar started without one of its declared secrets is healthy-looking and broken on
    # every request, and an env missing a service it asked for is not a normal-mode env.
    # An unseeded key is the expected landing state for a chart entry whose catalog property the
    # Secret does not carry yet. (Dropping a key from the fake catalog cannot model it: every other
    # SAMPLE_CATALOG_KEYS member is a key the deployment declares, whose absence is fatal instead.)
    with pytest.raises(ManifestInvalid) as exc:
        _compose_secret_service(
            secrets={"SOPS_AGE_KEY": "unseeded-catalog-key"},
            services=[{"use": "gitproxy", "expose": [6061]}, "postgres"],
        )
    message = str(exc.value)
    assert "gitproxy" in message  # the service that cannot be composed
    assert "unseeded-catalog-key" in message  # ...and the catalog key it wanted
    _assert_bare_fact(message)


def test_unknown_secret_value_refuses_naming_the_env_var_and_the_key() -> None:
    # TS-CAT-04, restored, and the case slice 099 started from (card #252). It is the secrets
    # VALUES (the catalog keys) that are checked, never the env var names — so the message names
    # BOTH: the env var locates the line in .kubecoder/config.yaml, the key says what is absent.
    with pytest.raises(ManifestInvalid) as exc:
        _compose_manifest(
            {
                **SAMPLE_MANIFEST,
                "secrets": {"OPENAI_API_KEY": "openai-api-key", "GHOST": "ghost-key"},
            }
        )
    message = str(exc.value)
    assert "GHOST" in message  # the env var that cannot be injected
    assert "ghost-key" in message  # ...and the catalog key it wanted
    assert "openai-api-key" not in message  # the sibling that resolves is not implicated
    _assert_bare_fact(message)


def _assert_bare_fact(message: str) -> None:
    """The refusal states the bare fact (slice 153 ruling): the catalog holds no such key, named.

    NEGATIVE by construction, because that is the half a positive check cannot see. No ESO
    vocabulary and no hourly-refresh or force-a-sync hint: the add race is not special-cased (R5),
    and a message teaching the dev to wait for it would be that carve-out in prose.
    `CatalogUnavailable` does ask whether the key has synced — that is the 503 path, where the
    Secret genuinely is the diagnosis.
    """
    assert "ESO" not in message
    assert "sync" not in message.lower()
    assert "refresh" not in message.lower()


def test_one_refusal_names_every_miss() -> None:
    # TS-CAT-05, restored with the bar raised: the old family filed one warning per name, and the
    # replacement must not collapse into a fix-one-restart-repeat loop. All five names at once —
    # including the catalog service whose own entry declares an absent key — yield ONE refusal
    # naming all five, so the dev fixes them in a single edit.
    config_dict = copy.deepcopy(SAMPLE_CONFIG)
    block = copy.deepcopy(SECRET_SERVICE_BLOCK)
    block["secrets"] = {"SOPS_AGE_KEY": "unseeded-catalog-key"}
    config_dict["services"]["gitproxy"] = block
    with pytest.raises(ManifestInvalid) as exc:
        _compose_manifest(
            {
                **SAMPLE_MANIFEST,
                "profile": "ghost-profile",
                "services": ["ghost-service", "gitproxy"],
                "secrets": {"OPENAI_API_KEY": "ghost-key"},
                "tools": [{"use": "ghost-toolchain"}],
            },
            config_dict=config_dict,
        )
    message = str(exc.value)
    for needle in (
        "ghost-profile",
        "ghost-service",
        "unseeded-catalog-key",
        "ghost-toolchain",
        "ghost-key",
    ):
        assert needle in message, needle


def test_manifest_without_profile_composes_on_the_default() -> None:
    # TS-CAT-06: `profile` is OPTIONAL — an absent one resolves to config.default_profile (whose
    # own catalog membership is checked at config load). NOT a refusal: this is the fleet-wide
    # regression the validator could introduce, since most environments never name a profile at all.
    manifest_dict = {k: v for k, v in SAMPLE_MANIFEST.items() if k != "profile"}
    composed = _compose_manifest(manifest_dict)
    assert composed.pod["spec"]["containers"][0]["name"] == "dev"  # the default profile's container


def test_empty_profile_composes_on_the_default() -> None:
    # TS-CAT-06: an EMPTY profile is falsy, and ControllerConfig.profile resolves `name or
    # default_profile` — so it means the default, exactly as an absent key does. The validator gates
    # on the same falsiness, which is why `profile: ""` is a fallback and not a refusal.
    composed = _compose_manifest({**SAMPLE_MANIFEST, "profile": ""})
    assert composed.pod["spec"]["containers"][0]["name"] == "dev"  # the default profile's container


def test_empty_services_and_secrets_compose() -> None:
    # TS-CAT-06: empty `services` / `secrets` blocks are valid — no service sidecar, no catalog env
    # ref, and nothing to resolve, so nothing to refuse.
    composed = _compose_manifest({**SAMPLE_MANIFEST, "services": [], "secrets": {}})
    init_names = {c["name"] for c in composed.pod["spec"]["initContainers"]}
    assert "postgres" not in init_names and "minio" not in init_names
    dev_env = {e["name"] for e in composed.pod["spec"]["containers"][0]["env"]}
    assert "OPENAI_API_KEY" not in dev_env


def test_validate_catalog_names_is_pure() -> None:
    # TS-CAT-07: the validator is a pure function of (manifest, config, catalog_names) — callable
    # directly, repeatable, and it mutates nothing. That is what lets it run TWICE on the create
    # path: once in the pre-provision region, where a refusal costs no mkdir, and again inside
    # compose(), which is the only seam restart's candidate reaches. The admissible names arrive as
    # a PARAMETER, which is what keeps it pure at all, since resolving them is a cluster read.
    config = ControllerConfig.model_validate(SAMPLE_CONFIG)
    names = frozenset(SAMPLE_CATALOG_KEYS)
    clean = Manifest.model_validate(SAMPLE_MANIFEST)
    bad = Manifest.model_validate(
        {**SAMPLE_MANIFEST, "profile": "ghost", "services": ["ghost-service"]}
    )

    assert validate_catalog_names(clean, config, names) is None
    assert validate_catalog_names(clean, config, names) is None  # repeatable, no state

    for _ in range(2):
        with pytest.raises(ManifestInvalid) as exc:
            validate_catalog_names(bad, config, names)
        assert "ghost" in str(exc.value) and "ghost-service" in str(exc.value)
    assert bad.profile == "ghost"  # the input is untouched
    assert bad.services == ["ghost-service"]


# --- slice 099 / R1: the admissible names come from the LIVE catalog Secret -------------------
#     Two failure branches that must never collapse into one:
#       (a) the catalog could not be read AT ALL      -> CatalogUnavailable, the seam refuses
#       (b) the catalog read fine, a manifest name is absent -> ManifestInvalid, exactly as before
#     Collapsing (a) into an empty admissible set would turn one missing Secret into a fleet-wide
#     admission outage — every running env's next restart rejecting every `secrets:` entry.
#     ``_compose_manifest`` resolves the names the way the bring-up and restart seams do (one
#     ``catalog_names()`` per attempt, handed to compose), so (a) surfaces out of the helper.


def test_compose_never_resolves_the_catalog_itself() -> None:
    # The mechanism behind the seams' single resolution (test_environment_service pins what it
    # buys): compose does no cluster I/O at all — it decides on the set it was handed, which is the
    # same set the create path already provisioned the service data directories from. Driven with a
    # catalog whose every read raises: composition succeeds, so it made none.
    config = ControllerConfig.model_validate(SAMPLE_CONFIG)
    composer = PodComposer(config, "kubecoder-prd", fake_secret_catalog(None), SAMPLE_DEPLOYMENT_ID)

    composed = composer.compose(
        ENV_ID,
        "pvginkel/DesignAssistant",
        Manifest.model_validate(SAMPLE_MANIFEST),
        "control-tok",
        f"{ENV_ID}.self-tok",
        "checksum-key",
        None,
        catalog_names=frozenset(SAMPLE_CATALOG_KEYS),
    )

    # ...and the handed set is what admits names: the manifest's `openai-api-key` is projected.
    dev_env = {e["name"] for e in composed.pod["spec"]["containers"][0]["env"]}
    assert "OPENAI_API_KEY" in dev_env


def test_admissible_names_come_from_the_live_secret_not_a_config_list() -> None:
    # CT-06, the direct test that the SOURCE moved. `late-arrival-key` is in no config fixture
    # anywhere — it exists only in the live Secret's key set — and a manifest naming it composes.
    # Before this slice the same manifest was a hard rejection, because the admissible set was
    # `ControllerConfig.secret_catalog`.
    catalog = fake_secret_catalog([*SAMPLE_CATALOG_KEYS, "late-arrival-key"])
    composed = _compose_manifest(
        {**SAMPLE_MANIFEST, "secrets": {"LATE": "late-arrival-key"}}, catalog=catalog
    )
    dev_env = {e["name"]: e for e in composed.pod["spec"]["containers"][0]["env"]}
    assert dev_env["LATE"]["valueFrom"]["secretKeyRef"] == {
        "name": CATALOG_SECRET_NAME,
        "key": "late-arrival-key",
    }


def test_a_config_shaped_secret_catalog_key_is_not_a_source_of_names() -> None:
    # The other half of CT-06: the config can no longer declare admissible names at all. A config
    # still carrying `secretCatalog` does not parse (extra=forbid — see test_config), and a name
    # present ONLY in such a list therefore cannot be admitted by any route. Here: the live Secret
    # is authoritative, so a manifest naming a key absent from IT is NOT injected, even though the
    # name would have been in the old config list. Here: the live Secret is authoritative, so a
    # manifest naming a key absent from IT refuses, even though the name would have been in the old
    # config list.
    with pytest.raises(ManifestInvalid) as exc:
        _compose_manifest(
            {**SAMPLE_MANIFEST, "secrets": {"OPENAI_API_KEY": "openai-api-key"}},
            catalog=fake_secret_catalog(SAMPLE_REQUIRED_KEYS),  # required keys only, no extras
        )

    assert "openai-api-key" in str(exc.value)


def test_unreadable_catalog_is_fatal_and_never_an_empty_set() -> None:
    # CT-07, and THE REGRESSION THAT MATTERS MOST. A test asserting only "composition failed" would
    # pass on the collapsed implementation (an unreadable catalog read as an empty admissible set,
    # rejecting every manifest name). So assert WHICH failure: CatalogUnavailable, NOT
    # ManifestInvalid — and on a manifest whose secret name IS admissible, which an empty set would
    # have rejected as a manifest fault.
    with pytest.raises(CatalogUnavailable) as exc:
        _compose_manifest(
            {**SAMPLE_MANIFEST, "secrets": {"OPENAI_API_KEY": "openai-api-key"}},
            catalog=fake_secret_catalog(None),  # no Secret seeded -> the read 404s
        )
    assert CATALOG_SECRET_NAME in str(exc.value)
    assert "does not exist" in str(exc.value)
    # the manifest is NOT implicated: nothing in the message points at the operator's own names
    assert "openai-api-key" not in str(exc.value)
    assert not isinstance(exc.value, ManifestInvalid)


def test_catalog_read_error_is_fatal_not_an_escaping_exception() -> None:
    # CT-07's second limb: a NON-404 read failure (403/500/timeout) — which K8sClient._get re-raises
    # rather than turning into None — is the same class of outcome as an absent Secret. It must not
    # escape as a raw ApiException, which on the restart path is an unhandled 500.
    class _Exploding(FakeCoreV1):
        def read_namespaced_secret(self, name, _ns, **_kw):
            raise _api_exception(403)

    with pytest.raises(CatalogUnavailable) as exc:
        _compose_manifest(SAMPLE_MANIFEST, catalog=fake_secret_catalog(core=_Exploding()))
    assert CATALOG_SECRET_NAME in str(exc.value)
    assert "could not be read" in str(exc.value)


def test_readable_catalog_missing_a_manifest_name_is_a_manifest_fault_not_a_catalog_one() -> None:
    # CT-07's split, asserted from the OTHER side, and the one slice 153 deliberately did NOT
    # collapse: both halves refuse now, but they refuse as different classes. An UNREADABLE catalog
    # is CatalogUnavailable — a 503 that hits every env's next restart alike and blames nothing the
    # operator wrote — while a readable catalog missing a name they asked for is ManifestInvalid, a
    # 422 naming their own file. Collapsing the two would turn one missing Secret into a fleet-wide
    # admission outage titled as the operator's mistake.
    with pytest.raises(ManifestInvalid) as exc:
        _compose_manifest({**SAMPLE_MANIFEST, "secrets": {"NOPE": "never-declared"}})

    assert "never-declared" in str(exc.value)
    assert not isinstance(exc.value, CatalogUnavailable)


@pytest.mark.parametrize("missing", sorted(SAMPLE_REQUIRED_KEYS))
def test_every_key_the_deployment_declares_is_required(missing: str) -> None:
    # CT-09 / qa_log A4: the keys the deployment's own ``kubeconfigs`` declare are the minimal set
    # it needs of the catalog Secret — a DEPLOYMENT invariant. Parametrized over all of them rather
    # than testing one, because "no per-key special-casing" is precisely the ruling and a single-key
    # test cannot pin it.
    keys = [k for k in SAMPLE_CATALOG_KEYS if k != missing]
    with pytest.raises(CatalogUnavailable) as exc:
        _compose_manifest(SAMPLE_MANIFEST, catalog=fake_secret_catalog(keys))
    assert missing in str(exc.value)
    assert CATALOG_SECRET_NAME in str(exc.value)
    assert str(exc.value).endswith(CATALOG_KEY_REMEDY)


def test_missing_prd_write_key_is_fatal_even_when_this_env_never_projects_it() -> None:
    # A4's ruling, at the point an implementation would most plausibly get it wrong: two of the
    # three declared keys are only projected under some conditions, and it is exactly there that a
    # "check what this env actually uses" implementation passes every other test in this file.
    # SAMPLE_CONFIG's two grants both default to denied, so this env would never mount
    # config-prd-write — and the missing key is STILL fatal.
    keys = [k for k in SAMPLE_CATALOG_KEYS if k != "kubeconfig-prd-write"]
    with pytest.raises(CatalogUnavailable) as exc:
        _compose_manifest(SAMPLE_MANIFEST, catalog=fake_secret_catalog(keys))
    message = str(exc.value)
    assert "kubeconfig-prd-write" in message
    # The detail is what the operator reads FIRST — it is the recorded EnvIssue.detail on the create
    # path and the restart 503's `detail`. On exactly this input it must not overclaim: this env
    # never projects the key, so a message saying the controller composes it into every environment
    # would send the operator to a pod that does not have it and teach the per-env model A4 rules
    # out.
    assert "every environment" not in message


def test_a_missing_github_rw_key_is_not_a_deployment_fault() -> None:
    # Slice 202 / R2: ``github-rw`` is NOT one of the keys the deployment declares for itself —
    # the clone token is an env var, and nothing at startup reads the catalog key. A deployment
    # whose catalog lacks it composes every env that does not ask for `rw` exactly as before.
    manifest = {**SAMPLE_MANIFEST, "capabilities": {"github": "none"}}
    keys = [k for k in SAMPLE_CATALOG_KEYS if k != "github-rw"]
    composed = _compose_manifest(manifest, catalog=fake_secret_catalog(keys))
    env = {e["name"]: e for e in composed.pod["spec"]["containers"][0]["env"]}
    assert "GH_TOKEN" not in env


def test_a_github_rw_manifest_against_a_catalog_without_the_key_is_refused_per_env() -> None:
    # R2's other half (D176 unchanged, only the declaring party moved): the env that ASKS for the
    # token is the one refused, as a manifest fault naming the key — not a fleet-wide 503.
    keys = [k for k in SAMPLE_CATALOG_KEYS if k != "github-rw"]
    with pytest.raises(ManifestInvalid) as exc:
        _compose_manifest(SAMPLE_MANIFEST, catalog=fake_secret_catalog(keys))
    message = str(exc.value)
    assert "github-rw" in message
    assert not isinstance(exc.value, CatalogUnavailable)


def test_empty_catalog_is_read_ok_with_no_keys_not_unreadable() -> None:
    # The branch that decides whether the two failure modes stayed split. A Secret that READS FINE
    # but carries no keys is NOT "unreadable": it fails the enumerated-key check, and its message
    # names the missing keys and says to add them. Conflating it with the unreadable branch (or the
    # reverse) re-collapses exactly the distinction CT-07 exists for.
    with pytest.raises(CatalogUnavailable) as exc:
        _compose_manifest(SAMPLE_MANIFEST, catalog=fake_secret_catalog(()))
    message = str(exc.value)
    assert "does not exist" not in message  # NOT the unreadable branch
    assert message.endswith(CATALOG_KEY_REMEDY)
    for key in SAMPLE_REQUIRED_KEYS:
        assert key in message


def test_deployment_invariant_wins_over_an_unknown_manifest_name() -> None:
    # Both faults at once. Whichever check runs first, the operator must NOT be sent to fix a
    # config file when the Secret is the problem — so the outcome is the deployment fault, and the
    # manifest's own typo is not what surfaces.
    keys = [k for k in SAMPLE_CATALOG_KEYS if k != "kubeconfig"]
    with pytest.raises(CatalogUnavailable) as exc:
        _compose_manifest(
            {**SAMPLE_MANIFEST, "secrets": {"NOPE": "ghost-key"}},
            catalog=fake_secret_catalog(keys),
        )
    message = str(exc.value)
    # ``kubeconfig`` is a PREFIX of ``kubeconfig-dev-write`` / ``kubeconfig-prd-write``, so a bare
    # substring check would also pass on a message naming only those two. Excluding them is what
    # makes this an assertion about the key that is actually missing.
    assert "kubeconfig-dev-write" not in message
    assert "kubeconfig-prd-write" not in message
    assert "kubeconfig" in message
    assert "ghost-key" not in message  # the manifest's own typo is NOT what surfaces


def test_the_catalog_title_names_the_catalog_and_never_config_yaml() -> None:
    # CT-33. The NEGATIVE is the assertion that matters: a title saying both would pass a
    # positive-only check while still sending the operator to fix a file that is fine.
    assert "catalog" in CATALOG_UNAVAILABLE_TITLE
    assert "config.yaml" not in CATALOG_UNAVAILABLE_TITLE
    assert "manifest" not in CATALOG_UNAVAILABLE_TITLE


def test_resolving_the_catalog_reads_keys_and_never_values() -> None:
    # The promise in docs/kubernetes/secrets-and-kubeconfig.md: catalog secrets reach a pod by
    # reference and are never read into the controller. The KEY set moved in-controller; the VALUES
    # did not. Seed a Secret whose values are unreadable garbage — resolution must not care.
    core = FakeCoreV1()
    core.secrets[CATALOG_SECRET_NAME] = SimpleNamespace(
        data={key: object() for key in SAMPLE_CATALOG_KEYS}  # not even base64, let alone a str
    )
    composed = _compose_manifest(SAMPLE_MANIFEST, catalog=fake_secret_catalog(None, core=core))
    assert composed.pod["metadata"]["name"] == ENV_ID


# --- slice 231 / D274: the controller forces no pull policy ---------------------------------
#     No container or ImageVolume the controller composes carries a pull policy of its choosing,
#     save the ``Always`` on a facility reference the bring-up found no digest for (the next
#     section; these compose with no resolution). A catalog entry's declared ``imagePullPolicy``
#     reaches its container unchanged, and the home-seed and policy-render inits follow their
#     profile's ``mainContainer``; anything else is left to Kubernetes' tag-based default.

# Every container and init container of the full spread below: the four built FROM SCRATCH
# (policy-render, home-seed, samba, kaniko), the raw-dict passthroughs (dev, a toolchain, both
# services) and an author-supplied inline tool.
_PULL_POLICY_SPREAD = {
    "dev",
    "policy-render",
    "home-seed",
    "samba",
    "kaniko",
    "esp-idf",
    "esp-idf-tool",
    "postgres",
    "minio",
}


# The manifest that reaches every container kind in :data:`_PULL_POLICY_SPREAD`.
_SPREAD_MANIFEST = {
    **SAMPLE_MANIFEST,
    "tools": [_TOOL_RENAMED, {"use": "esp-idf"}],
    "imageBuilder": True,
}


def _spread_config(config_dict: dict) -> dict:
    """SAMPLE_CONFIG-derived ``config_dict`` + the samba and image-builder blocks."""
    config_dict = copy.deepcopy(config_dict)
    config_dict["samba"] = copy.deepcopy(SAMBA_CONFIG_BLOCK)
    config_dict["kaniko"] = copy.deepcopy(IMAGE_BUILDER_CONFIG_BLOCK)
    return config_dict


def _compose_pull_policy_spread(config_dict: dict, *, images=None):
    """Compose :data:`_SPREAD_MANIFEST` against :func:`_spread_config` of ``config_dict``."""
    return _compose_manifest(
        _SPREAD_MANIFEST, config_dict=_spread_config(config_dict), images=images
    )


def test_no_composed_container_or_image_volume_carries_a_pull_policy() -> None:
    # The invariant, as ONE walk: with a config that declares no policy anywhere, no container,
    # init container or ImageVolume in the composed pod carries one. Deliberately NOT an
    # enumeration of today's composers — a container or volume the composer starts emitting later
    # fails this the moment it writes a policy of its own.
    spec = _compose_pull_policy_spread(SAMPLE_CONFIG).pod["spec"]
    containers = [*spec["containers"], *spec["initContainers"]]
    for container in containers:
        assert "imagePullPolicy" not in container, container["name"]
    image_volumes = [v for v in spec["volumes"] if "image" in v]
    for volume in image_volumes:
        assert set(volume["image"]) == {"reference"}, volume["name"]
    # ...and the walk is not vacuous: it reached every container kind and all three ImageVolumes.
    assert {c["name"] for c in containers} >= _PULL_POLICY_SPREAD
    assert {v["name"] for v in image_volumes} == {"worker", "vsix", "home-local"}


def test_declared_pull_policy_reaches_its_container_unchanged() -> None:
    # Each catalog entry declares a DIFFERENT policy, so a container carrying the right one proves
    # passthrough of its own entry's declaration, not a constant the composer writes. The home-seed
    # and policy-render inits run the profile's image and follow the profile's declaration; minio
    # declares none and gets none; the from-scratch sidecars have no raw dict and carry none.
    config_dict = copy.deepcopy(SAMPLE_CONFIG)
    config_dict["profiles"]["claude-dev"]["mainContainer"]["imagePullPolicy"] = "Never"
    config_dict["services"]["postgres"]["container"]["imagePullPolicy"] = "Always"
    config_dict["toolchains"]["esp-idf"]["container"]["imagePullPolicy"] = "IfNotPresent"
    composed = _compose_pull_policy_spread(config_dict)
    assert composed.pod["spec"]["containers"][0]["imagePullPolicy"] == "Never"  # dev
    assert _sidecar(composed, "home-seed")["imagePullPolicy"] == "Never"
    assert _sidecar(composed, "policy-render")["imagePullPolicy"] == "Never"
    assert _sidecar(composed, "postgres")["imagePullPolicy"] == "Always"
    assert _sidecar(composed, "esp-idf")["imagePullPolicy"] == "IfNotPresent"
    for name in ("minio", "samba", "kaniko", "esp-idf-tool"):
        assert "imagePullPolicy" not in _sidecar(composed, name), name


@pytest.mark.parametrize("init_name", ["home-seed", "policy-render"])
@pytest.mark.parametrize("policy", [None, "Always", "IfNotPresent"])
def test_a_run_to_completion_init_pulls_as_its_profile_declares(policy, init_name) -> None:
    # Each of the composer's two inits copies its image out of the profile's ``mainContainer``, and
    # its pull policy with it — present exactly when the profile declares one, and then the same
    # value the dev container carries.
    config_dict = copy.deepcopy(SAMPLE_CONFIG)
    if policy is not None:
        config_dict["profiles"]["claude-dev"]["mainContainer"]["imagePullPolicy"] = policy
    composed = _compose_manifest(SAMPLE_MANIFEST, config_dict=config_dict)
    init = _sidecar(composed, init_name)
    dev = composed.pod["spec"]["containers"][0]
    assert init["image"] == dev["image"]
    assert init.get("imagePullPolicy") == dev.get("imagePullPolicy") == policy


def test_inline_manifest_tool_gets_no_pull_policy() -> None:
    # CARVE-OUT, asserted as a carve-out so a later reader cannot read it as an oversight: an
    # author-supplied inline ManifestTool image is used as the repo author specifies, and
    # ``ManifestTool`` is extra="forbid" with no such field, so the composer adds none.
    tool = _sidecar(_compose_manifest({**SAMPLE_MANIFEST, "tools": [_TOOL]}), "esp-idf")
    assert "imagePullPolicy" not in tool


# --- slice 231 / D274: facility images composed at the bring-up's resolution ----------------
#     The bring-up resolves :meth:`PodComposer.facility_images` and hands compose() the answer;
#     composition substitutes it into the facility containers and the local-home volume only.

_DEV_IMAGE = SAMPLE_CONFIG["profiles"]["claude-dev"]["mainContainer"]["image"]
_LOCAL_HOME_IMAGE = SAMPLE_CONFIG["images"]["localHome"]
_ESP_IDF_IMAGE = SAMPLE_CONFIG["toolchains"]["esp-idf"]["container"]["image"]
# The spread's facility references by the container that runs each; the local-home volume's apart.
_SPREAD_FACILITY_BY_CONTAINER = {
    "dev": _DEV_IMAGE,
    POLICY_RENDER_NAME: _DEV_IMAGE,
    HOME_SEED_NAME: _DEV_IMAGE,
    "postgres": SAMPLE_CONFIG["services"]["postgres"]["container"]["image"],
    "minio": SAMPLE_CONFIG["services"]["minio"]["container"]["image"],
    "esp-idf": _ESP_IDF_IMAGE,
    IMAGE_BUILDER_CONTAINER_NAME: IMAGE_BUILDER_CONFIG_BLOCK["image"],
}
_SPREAD_FACILITY = {*_SPREAD_FACILITY_BY_CONTAINER.values(), _LOCAL_HOME_IMAGE}


def _at_digest(ref: str) -> str:
    return f"{ref.rsplit(':', 1)[0]}@{sample_digest(ref)}"


def _spread_containers(composed) -> dict[str, dict]:
    spec = composed.pod["spec"]
    return {c["name"]: c for c in [*spec["containers"], *spec["initContainers"]]}


def _image_volumes(composed) -> dict[str, dict]:
    return {v["name"]: v["image"] for v in composed.pod["spec"]["volumes"] if "image" in v}


def test_facility_images_are_the_references_a_pod_runs_its_facility_from() -> None:
    # Not the worker, vsix and samba pins, and not the inline tool — whose image here is the SAME
    # reference as the esp-idf toolchain's, which is facility through the toolchain alone.
    config = ControllerConfig.model_validate(_spread_config(SAMPLE_CONFIG))
    composer = PodComposer(config, "kubecoder-prd", fake_secret_catalog(), SAMPLE_DEPLOYMENT_ID)
    assert _TOOL_RENAMED["image"] == _ESP_IDF_IMAGE
    assert composer.facility_images(Manifest.model_validate(_SPREAD_MANIFEST)) == _SPREAD_FACILITY
    floor = composer.facility_images(recovery_manifest("pvginkel/DesignAssistant"))
    assert floor == {_DEV_IMAGE, _LOCAL_HOME_IMAGE}


def test_deployment_facility_images_are_every_facility_reference_the_config_names() -> None:
    # The spread config names a samba image too, which is an app pin and so not among them.
    config_dict = _spread_config(SAMPLE_CONFIG)
    config_dict["profiles"]["big"] = {
        "mainContainer": {
            "name": "dev",
            "image": "registry:5000/kube-coder-dev:big",
            "resources": {"limits": {"memory": "16Gi"}},
        }
    }
    config = ControllerConfig.model_validate(config_dict)
    assert deployment_facility_images(config) == {
        *_SPREAD_FACILITY,
        "registry:5000/kube-coder-dev:big",
    }


def test_resolved_facility_images_compose_at_their_digests() -> None:
    images = {ref: PinnedImage(_at_digest(ref)) for ref in _SPREAD_FACILITY}
    composed = _compose_pull_policy_spread(SAMPLE_CONFIG, images=images)
    containers = _spread_containers(composed)
    for name, ref in _SPREAD_FACILITY_BY_CONTAINER.items():
        assert containers[name]["image"] == _at_digest(ref), name
        assert "imagePullPolicy" not in containers[name], name
    # The dev container and the two inits that run its image run one digest.
    assert containers["dev"]["image"] == containers[HOME_SEED_NAME]["image"]
    assert containers["dev"]["image"] == containers[POLICY_RENDER_NAME]["image"]
    volumes = _image_volumes(composed)
    assert volumes["home-local"] == {"reference": _at_digest(_LOCAL_HOME_IMAGE)}
    # The app's pins and the author's inline tool are composed as written.
    assert volumes[WORKER_VOLUME_NAME] == {"reference": SAMPLE_CONFIG["images"]["worker"]}
    assert volumes[VSIX_VOLUME_NAME] == {"reference": SAMPLE_CONFIG["images"]["vsix"]}
    assert containers["esp-idf-tool"]["image"] == _TOOL_RENAMED["image"]
    assert containers["samba"]["image"] == SAMBA_CONFIG_BLOCK["image"]


@pytest.mark.parametrize(
    "pinned",
    [PinnedImage(_at_digest(_ESP_IDF_IMAGE)), PinnedImage(_ESP_IDF_IMAGE, "Always")],
    ids=["a digest", "the fallback"],
)
def test_samba_is_composed_as_written_whatever_the_bring_up_resolved(pinned) -> None:
    # Samba's image is an app pin. A facility container on the very same reference follows the
    # bring-up's resolution, and samba still does not.
    config_dict = _spread_config(SAMPLE_CONFIG)
    config_dict["samba"]["image"] = _ESP_IDF_IMAGE
    composed = _compose_manifest(
        _SPREAD_MANIFEST, config_dict=config_dict, images={_ESP_IDF_IMAGE: pinned}
    )
    containers = _spread_containers(composed)
    assert containers["esp-idf"]["image"] == pinned.reference
    assert containers["esp-idf"].get("imagePullPolicy") == pinned.pull_policy
    assert containers["samba"]["image"] == _ESP_IDF_IMAGE
    assert "imagePullPolicy" not in containers["samba"]
    recorded = composed.pod["metadata"]["annotations"].get(CATALOG_IMAGES_ANNOTATION, "{}")
    assert "samba" not in json.loads(recorded)


def test_a_toolchain_named_samba_is_facility_where_no_samba_is_composed() -> None:
    config_dict = copy.deepcopy(SAMPLE_CONFIG)
    config_dict["toolchains"]["samba"] = copy.deepcopy(config_dict["toolchains"]["esp-idf"])
    composed = _compose_manifest(
        {**SAMPLE_MANIFEST, "tools": [{"use": "samba"}]},
        config_dict=config_dict,
        images={_ESP_IDF_IMAGE: PinnedImage(_at_digest(_ESP_IDF_IMAGE))},
    )
    assert _sidecar(composed, "samba")["image"] == _at_digest(_ESP_IDF_IMAGE)


def test_a_digest_composed_container_is_annotated_with_its_catalog_image() -> None:
    # What lets a still-starting env's status reason name the tag, never the digest.
    images = {ref: PinnedImage(_at_digest(ref)) for ref in _SPREAD_FACILITY}
    composed = _compose_pull_policy_spread(SAMPLE_CONFIG, images=images)
    annotation = composed.pod["metadata"]["annotations"][CATALOG_IMAGES_ANNOTATION]
    assert json.loads(annotation) == _SPREAD_FACILITY_BY_CONTAINER
    unresolved = _compose_pull_policy_spread(SAMPLE_CONFIG)
    assert CATALOG_IMAGES_ANNOTATION not in unresolved.pod["metadata"]["annotations"]


def test_a_digest_composed_image_volume_is_annotated_with_its_catalog_image() -> None:
    # Slice 253: the local-home volume's pin is recorded beside the containers', under its own
    # annotation, so the image-drift read can compare it. The worker and vsix volumes are the
    # app's pins, composed as written, and are not recorded.
    images = {ref: PinnedImage(_at_digest(ref)) for ref in _SPREAD_FACILITY}
    composed = _compose_pull_policy_spread(SAMPLE_CONFIG, images=images)
    annotations = composed.pod["metadata"]["annotations"]
    assert json.loads(annotations[CATALOG_IMAGE_VOLUMES_ANNOTATION]) == {
        "home-local": _LOCAL_HOME_IMAGE
    }
    # The containers' record is its own, and names no volume.
    assert json.loads(annotations[CATALOG_IMAGES_ANNOTATION]) == _SPREAD_FACILITY_BY_CONTAINER
    unresolved = _compose_pull_policy_spread(SAMPLE_CONFIG)
    assert CATALOG_IMAGE_VOLUMES_ANNOTATION not in unresolved.pod["metadata"]["annotations"]


def test_the_fallback_pulls_always_where_no_policy_is_declared() -> None:
    # A reference with no digest to compose is composed as written, pulling Always — the one policy
    # the controller writes, and only where the catalog entry declares none.
    config_dict = copy.deepcopy(SAMPLE_CONFIG)
    config_dict["services"]["postgres"]["container"]["imagePullPolicy"] = "IfNotPresent"
    images = {ref: PinnedImage(ref, "Always") for ref in _SPREAD_FACILITY}
    composed = _compose_pull_policy_spread(config_dict, images=images)
    containers = _spread_containers(composed)
    for name, ref in _SPREAD_FACILITY_BY_CONTAINER.items():
        assert containers[name]["image"] == ref, name
        expected = "IfNotPresent" if name == "postgres" else "Always"
        assert containers[name]["imagePullPolicy"] == expected, name
    assert "imagePullPolicy" not in containers["esp-idf-tool"]
    assert "imagePullPolicy" not in containers["samba"]
    volumes = _image_volumes(composed)
    assert volumes["home-local"] == {"reference": _LOCAL_HOME_IMAGE, "pullPolicy": "Always"}
    assert set(volumes[WORKER_VOLUME_NAME]) == set(volumes[VSIX_VOLUME_NAME]) == {"reference"}
    # Nothing was composed at another reference, so there is nothing to annotate.
    assert CATALOG_IMAGES_ANNOTATION not in composed.pod["metadata"]["annotations"]
    assert CATALOG_IMAGE_VOLUMES_ANNOTATION not in composed.pod["metadata"]["annotations"]


def test_the_recovery_floor_composes_at_its_resolved_images() -> None:
    config = ControllerConfig.model_validate(SAMPLE_CONFIG)
    composer = PodComposer(config, "kubecoder-prd", fake_secret_catalog(), SAMPLE_DEPLOYMENT_ID)
    images = {ref: PinnedImage(_at_digest(ref)) for ref in (_DEV_IMAGE, _LOCAL_HOME_IMAGE)}
    composed = composer.compose_recovery(
        ENV_ID,
        "pvginkel/DesignAssistant",
        "control-tok",
        f"{ENV_ID}.self-tok",
        "checksum-key",
        None,
        images=images,
    )
    assert composed.pod["spec"]["containers"][0]["image"] == _at_digest(_DEV_IMAGE)
    assert _sidecar(composed, HOME_SEED_NAME)["image"] == _at_digest(_DEV_IMAGE)
    assert _image_volumes(composed)["home-local"] == {"reference": _at_digest(_LOCAL_HOME_IMAGE)}


# --- slice 102: the merged profile+manifest `env` on the dev container (D167) ------------
#
# CT-03 (precedence), CT-04 (projection), CT-17 (the motivating case), CT-18 (scope guard) and
# CT-10 (the reserved-set drift guard, at the end of this block).


def _config_with_profile_env(env: list[dict]) -> dict:
    config_dict = copy.deepcopy(SAMPLE_CONFIG)
    config_dict["profiles"]["claude-dev"]["env"] = env
    return config_dict


def _dev_env_map(composed) -> dict[str, dict]:
    return {e["name"]: e for e in composed.pod["spec"]["containers"][0]["env"]}


def _dev_env_names(composed) -> list[str]:
    return [e["name"] for e in composed.pod["spec"]["containers"][0]["env"]]


def test_keycloak_realm_resolves_both_ways() -> None:
    # CT-17 (R1+R2+R3) — THE SLICE'S OWN END-TO-END CASE, both halves side by side, which is what
    # makes this pair R2's precedence rule rather than two unrelated assertions. A project with no
    # override gets the setup-wide default; Design Assistant, which overrides it in its manifest,
    # gets its own realm. (Its real manifest lives in its own repo — the slice proves the
    # mechanism.)
    config_dict = _config_with_profile_env([{"name": "KEYCLOAK_REALM", "value": "homelab-dev"}])

    no_override = _compose_manifest(SAMPLE_MANIFEST, config_dict=config_dict)
    assert _dev_env_map(no_override)["KEYCLOAK_REALM"] == {
        "name": "KEYCLOAK_REALM",
        "value": "homelab-dev",
    }

    overridden = _compose_manifest(
        {**SAMPLE_MANIFEST, "env": [{"name": "KEYCLOAK_REALM", "value": "kensho-dev"}]},
        config_dict=config_dict,
    )
    assert _dev_env_map(overridden)["KEYCLOAK_REALM"] == {
        "name": "KEYCLOAK_REALM",
        "value": "kensho-dev",
    }
    # the winning name appears exactly once — the manifest REPLACES, it does not shadow
    assert _dev_env_names(overridden).count("KEYCLOAK_REALM") == 1


def test_merged_env_unions_names_present_at_only_one_level() -> None:
    # CT-03 (R2, the union half): a name declared only in the profile and a name declared only in
    # the manifest both reach the dev container, alongside the overridden one.
    composed = _compose_manifest(
        {
            **SAMPLE_MANIFEST,
            "env": [
                {"name": "KEYCLOAK_REALM", "value": "kensho-dev"},
                {"name": "MANIFEST_ONLY", "value": "from-manifest"},
            ],
        },
        config_dict=_config_with_profile_env(
            [
                {"name": "KEYCLOAK_REALM", "value": "homelab-dev"},
                {"name": "PROFILE_ONLY", "value": "from-profile"},
            ]
        ),
    )
    env = _dev_env_map(composed)
    assert env["KEYCLOAK_REALM"]["value"] == "kensho-dev"  # manifest wins
    assert env["PROFILE_ONLY"]["value"] == "from-profile"  # profile-only, unioned in
    assert env["MANIFEST_ONLY"]["value"] == "from-manifest"  # manifest-only, unioned in


def test_profile_env_alone_projects() -> None:
    # One level declaring `env` is enough — no manifest `env` needed for the setup-wide default to
    # reach the container.
    composed = _compose_manifest(
        SAMPLE_MANIFEST, config_dict=_config_with_profile_env([{"name": "ONLY", "value": "p"}])
    )
    assert _dev_env_map(composed)["ONLY"]["value"] == "p"


def test_manifest_env_alone_projects() -> None:
    # ...and the same the other way round, with the shipped profile declaring nothing.
    composed = _compose_manifest({**SAMPLE_MANIFEST, "env": [{"name": "ONLY", "value": "m"}]})
    assert _dev_env_map(composed)["ONLY"]["value"] == "m"


def test_projected_env_entries_are_plain_values_never_refs() -> None:
    # CT-04: the merged set lands as plain {name, value} entries — no valueFrom at either level
    # (secret material keeps its own path through manifest.secrets -> secretKeyRef).
    composed = _compose_manifest(
        {**SAMPLE_MANIFEST, "env": [{"name": "MANIFEST_ONLY", "value": "m"}]},
        config_dict=_config_with_profile_env([{"name": "PROFILE_ONLY", "value": "p"}]),
    )
    env = _dev_env_map(composed)
    assert env["PROFILE_ONLY"] == {"name": "PROFILE_ONLY", "value": "p"}
    assert env["MANIFEST_ONLY"] == {"name": "MANIFEST_ONLY", "value": "m"}


def test_no_env_at_either_level_leaves_the_dev_env_block_unchanged() -> None:
    # CT-18: with neither level declaring `env`, the dev container's env block is exactly today's
    # — no spurious entry and NO REORDERING of the existing block. The full ordered name sequence
    # is pinned (the values are pinned by test_dev_container_env_and_mounts), so an insertion
    # anywhere in the platform block, not just at its end, fails here.
    assert _dev_env_names(_compose()) == [
        "HOME",
        "TZ",
        "PATH",
        "KUBECODER_ENVIRONMENT_ID",
        "KUBECODER_ENV_JSON",
        "KUBECODER_TOOL_ACTIVATION_JSON",
        "KUBECODER_CONTROL_PORT",
        "KUBECODER_WORK_ROOT",
        "VSCODE_CLI_DATA_DIR",
        "VSCODE_CLI_USE_FILE_KEYCHAIN",
        "VSCODE_CLI_DISABLE_KEYCHAIN_ENCRYPT",
        "KUBECODER_CONTROL_TOKEN",
        "KUBECODER_ENV_TOKEN",
        "KUBECODER_CONTROLLER_URL",
        "KUBECODER_MANUAL_URL",
        "GH_TOKEN",  # conditional: SAMPLE_MANIFEST's github level maps to a catalog key
        "OPENAI_API_KEY",  # the manifest's named secrets, appended last
    ]


def test_merged_env_lands_above_the_catalog_secret_refs() -> None:
    # The forwarded question from task 01's review, settled and pinned. An author may legally name
    # the same variable in both `env` and `secrets` (neither is platform-owned; no rule forbids
    # it, by this slice's ruling), so both entries reach the pod spec. The merged plain set is
    # inserted ABOVE the secret-ref loop, so it is the `secretKeyRef` entry that ends up last
    # rather than a plain value shadowing secret material.
    composed = _compose_manifest(
        {**SAMPLE_MANIFEST, "env": [{"name": "OPENAI_API_KEY", "value": "plain"}]}
    )
    names = _dev_env_names(composed)
    assert names.count("OPENAI_API_KEY") == 2
    dev_env = composed.pod["spec"]["containers"][0]["env"]
    entries = [e for e in dev_env if e["name"] == "OPENAI_API_KEY"]
    assert entries[0] == {"name": "OPENAI_API_KEY", "value": "plain"}
    assert entries[1]["valueFrom"]["secretKeyRef"]["key"] == "openai-api-key"
    # and the plain entry sits after the platform block, not interleaved into it
    assert names.index("OPENAI_API_KEY") > names.index("KUBECODER_CONTROLLER_URL")


def test_merged_env_reaches_the_dev_container_only() -> None:
    # CT-18 (R3 scope guard, operator ruling): service, toolchain and inline-tool sidecars are OUT
    # — a catalog entry already carries its own container.env. Compose a pod carrying both service
    # sidecars, an inline tool, a catalog toolchain and the home-seed init, and assert none of them
    # gained the projected names.
    composed = _compose_manifest(
        {
            **SAMPLE_MANIFEST,
            "env": [{"name": "MANIFEST_ONLY", "value": "m"}],
            "tools": [_TOOL_RENAMED, {"use": "esp-idf"}],
        },
        config_dict=_config_with_profile_env([{"name": "PROFILE_ONLY", "value": "p"}]),
    )
    projected = {"PROFILE_ONLY", "MANIFEST_ONLY"}
    assert projected <= set(_dev_env_names(composed))
    for container in composed.pod["spec"]["initContainers"]:
        gained = projected & {e["name"] for e in container.get("env", [])}
        assert not gained, f"{container['name']} gained {gained}"


# --- CT-10: the reserved-name set is mechanically tied to what _dev_env actually emits ---
#
# THE GOVERNING RULE, which is what keeps this guard from going vacuous: every exception allowed
# below comes from a literal THIS TEST declares. Deriving the "user set" by subtracting the
# reserved set from the emitted names would make the assertion true by construction for any input
# — including a _dev_env that has grown an unreserved platform var — and would destroy exactly the
# drift detection these two tests exist to provide, while still passing.

_GUARD_PROFILE_ENV = [{"name": "PROFILE_ONLY", "value": "p"}]
_GUARD_MANIFEST_ENV = [{"name": "MANIFEST_ONLY", "value": "m"}]
_GUARD_SECRETS = {"OPENAI_API_KEY": "openai-api-key"}
_GUARD_DEPLOYMENT_SECRETS = {"DEPLOYMENT_ONLY": "openai-api-key"}
_GUARD_DEPLOYMENT_ENV = {"DEPLOYMENT_PLAIN_ONLY": "d"}
# The exception set, fixed HERE rather than read back out of the composer's output. Three classes:
# the author-chosen manifest.secrets keys, the merged profile+manifest user set, and the
# deployment-wide env and secrets names.
_GUARD_DECLARED_NAMES = {
    "PROFILE_ONLY",
    "MANIFEST_ONLY",
    "OPENAI_API_KEY",
    "DEPLOYMENT_ONLY",
    "DEPLOYMENT_PLAIN_ONLY",
}


def test_every_platform_env_name_is_reserved_zero_exception_case() -> None:
    """The drift detector proper: with no profile `env`, no manifest `env` and no `secrets`, the
    exception set is EMPTY, so the assertion reduces to "every name the composer emits is covered
    by the shared reserved rule" — with nothing to game.

    How it fails, concretely: someone adds a new platform var to `_dev_env` — say `NEW_TOOL_HOME`
    — without adding it to `PLATFORM_ENV_NAMES`. The composer emits it; it has no `KUBECODER_`
    prefix and is not on the explicit list, so `is_platform_env_name` returns False and this
    assertion fails naming it. That is the whole point of the guard, and it is why contracts'
    reserved set can be trusted despite contracts being unable to import the controller.

    (A `KUBECODER_`-prefixed addition is covered by the prefix predicate BY DESIGN and correctly
    does not fail — D106 makes the prefix the rule. The class this catches is a NON-prefixed
    platform var, precisely the class `GH_TOKEN` / `TZ` / `VSCODE_CLI_*` already occupy.)
    """
    manifest = {k: v for k, v in SAMPLE_MANIFEST.items() if k != "secrets"}
    composed = _compose_with_name_and_manifest(manifest, name="My Env")
    emitted = _dev_env_names(composed)
    # both conditional emissions are exercised, so the guard cannot silently miss those branches
    assert "KUBECODER_ENVIRONMENT_NAME" in emitted  # only when a display name is set
    assert "GH_TOKEN" in emitted  # only at a github level that maps to a catalog key
    unreserved = [name for name in emitted if not is_platform_env_name(name)]
    assert unreserved == [], (
        f"{unreserved} reach the dev container but are not covered by the shared reserved rule — "
        "add them to kubecoder_contracts.PLATFORM_ENV_NAMES (or give them the KUBECODER_ prefix), "
        "or an author could declare and shadow them"
    )


def test_every_emitted_env_name_is_reserved_or_declared_coexistence_case() -> None:
    """The coexistence case: with a profile `env`, a manifest `env`, `manifest.secrets` AND the
    deployment-wide `env` and `secrets` all declared, every emitted name is either covered by the
    reserved rule or is one of the names this fixture literally declared.

    This proves the guard TOLERATES the declared classes without being weakened by them — the
    exception set is still a fixed literal, so an unreserved platform var still falls through.
    """
    config_dict = {
        **_config_with_profile_env(_GUARD_PROFILE_ENV),
        "env": _GUARD_DEPLOYMENT_ENV,
        "secrets": _GUARD_DEPLOYMENT_SECRETS,
    }
    composed = _compose_with_name_and_manifest(
        {**SAMPLE_MANIFEST, "env": _GUARD_MANIFEST_ENV, "secrets": _GUARD_SECRETS},
        name="My Env",
        config_dict=config_dict,
    )
    emitted = _dev_env_names(composed)
    assert "KUBECODER_ENVIRONMENT_NAME" in emitted
    assert "GH_TOKEN" in emitted
    assert _GUARD_DECLARED_NAMES <= set(emitted)  # the fixture's own names really are projected
    leaked = [
        name
        for name in emitted
        if not is_platform_env_name(name) and name not in _GUARD_DECLARED_NAMES
    ]
    assert leaked == [], (
        f"{leaked} are neither reserved nor declared by this fixture — either a platform var was "
        "added to _dev_env without being reserved, or the composer grew a third class of name"
    )


def _compose_with_name_and_manifest(manifest_dict, *, name, config_dict=None):
    config = ControllerConfig.model_validate(config_dict or SAMPLE_CONFIG)
    manifest = Manifest.model_validate(manifest_dict)
    composer = PodComposer(config, "kubecoder-prd", fake_secret_catalog(), SAMPLE_DEPLOYMENT_ID)
    return composer.compose(
        ENV_ID,
        "pvginkel/DesignAssistant",
        manifest,
        "control-tok",
        f"{ENV_ID}.self-tok",
        "checksum-key",
        name,
        catalog_names=composer.catalog_names(),
    )


# --- the recovery shape (slice 151, D205) ----------------------------------------------
# THE STANDING TEST the design's first risk asks for. The floor is exercised only during config
# faults, so a deployment-values or image change that breaks it would otherwise surface exactly
# when the safety net is needed and nowhere else. Composing and validating it on every suite run is
# what turns that into a red here instead.


def _compose_recovery(*, config_dict=None, catalog=None, name=None):
    config = ControllerConfig.model_validate(config_dict or SAMPLE_CONFIG)
    composer = PodComposer(
        config,
        "kubecoder-prd",
        catalog if catalog is not None else fake_secret_catalog(),
        SAMPLE_DEPLOYMENT_ID,
    )
    return composer.compose_recovery(
        ENV_ID,
        "pvginkel/DesignAssistant",
        "control-tok",
        f"{ENV_ID}.self-tok",
        "checksum-key",
        name,
    )


def test_the_recovery_pod_is_the_floor_and_nothing_else() -> None:
    # R3's list, asserted item by item: the dev container from the DEPLOYMENT's default profile
    # (image + resources), the env's own dataset (work/ + state/), the tokens Secret and the worker
    # daemon — and nothing else. No sidecars, no Service, no ports.
    composed = _compose_recovery()
    pod = composed.pod
    main = SAMPLE_CONFIG["profiles"]["claude-dev"]["mainContainer"]

    assert [c["name"] for c in pod["spec"]["containers"]] == ["dev"]
    dev = pod["spec"]["containers"][0]
    assert dev["image"] == main["image"]
    assert dev["resources"]["limits"]["memory"] == main["resources"]["limits"]["memory"]
    assert dev["args"] == ["/opt/kubecoder/bin/worker"]  # the worker daemon, as on any env pod

    mounts = {m["name"]: m["mountPath"] for m in dev["volumeMounts"]}
    assert mounts["work"] == "/work"  # the checkout the dev is here to fix
    assert mounts["state"] == "/var/lib/kubecoder-worker"
    vols = {v["name"]: v for v in pod["spec"]["volumes"]}
    assert vols["work"]["hostPath"]["path"] == f"/zpool-dev/{ENV_REL}/work"

    env = {e["name"]: e for e in dev["env"]}
    assert env["KUBECODER_CONTROL_TOKEN"]["valueFrom"]["secretKeyRef"] == {
        "name": f"{ENV_ID}-control",
        "key": "controlToken",
    }
    # R4: no GitHub grant in recovery, whatever the deployment default says. VS Code forwards the
    # dev's own credentials, and the mounted grant returns with the normal env.
    assert "GH_TOKEN" not in env
    # …and no kubeconfig either: every one of them is a non-optional Secret volume selecting a key
    # out of the catalog Secret, and the worker is told the same (D085), so the floor advertises
    # no cluster access it does not carry.
    assert "kubeconfig" not in vols
    assert [m for m in mounts if m.startswith("kubeconfig")] == []
    worker_env = json.loads(composed.config_map(None)["data"]["env.json"])
    assert worker_env["kubeconfigs"] == []
    # the env's own declarations reach nothing: no service/tool sidecars, no Service, no ports
    assert composed.service is None
    assert composed.front_services == []
    assert "svc-postgres" not in vols

    # Slice 171: a recovery env is manifest-less by construction, so its tunnel follows the
    # DEPLOYMENT switch like every other env's — the floor guarantees a pod and a checkout, never
    # a tunnel.
    assert worker_env["codeTunnel"] is None


def test_the_recovery_pod_carries_the_tunnel_where_the_deployment_enabled_it() -> None:
    # The other half of slice 171 on the floor: nothing about recovery mode opts an env out, so an
    # enabled deployment composes the block there exactly as on a normal env.
    composed = _compose_recovery(config_dict={**SAMPLE_CONFIG, "codeTunnel": {"enabled": True}})
    worker_env = json.loads(composed.config_map(None)["data"]["env.json"])
    assert worker_env["codeTunnel"]["tunnelName"] == short_tunnel_name(ENV_ID)


def test_the_recovery_pod_carries_the_envs_identity_but_no_configuration() -> None:
    # What "derived from nothing the repo or the catalog says" excludes is the CONFIG FILE and the
    # catalog — not the env's own identity. The dev still lands in their checkout, and the card
    # still names the environment.
    composed = _compose_recovery(name="My Env")
    worker_env = json.loads(composed.config_map(None)["data"]["env.json"])
    dev_env = {e["name"]: e for e in composed.pod["spec"]["containers"][0]["env"]}

    assert worker_env["cwd"] == "DesignAssistant"
    assert dev_env["KUBECODER_ENVIRONMENT_ID"]["value"] == ENV_ID
    assert dev_env["KUBECODER_ENVIRONMENT_NAME"]["value"] == "My Env"
    assert worker_env["repoDirs"] == ["DesignAssistant"]


def test_the_recovery_pod_names_no_catalog_key_and_is_the_same_pod_without_one() -> None:
    # Catalog-independence is load-bearing, not incidental: an unreadable catalog Secret is one of
    # the faults that ROUTES here, so a floor that needed the catalog would be unavailable in the
    # very case it exists for. `compose_recovery` never resolves it, and the pod is the same pod.
    #
    # Equality alone cannot see that, though: two identically UNSTARTABLE pods are equal too. What
    # decides it is that neither names the catalog Secret at all — its volumes are non-optional, so
    # a floor referencing it would be created and then held in ContainerCreating by the kubelet
    # exactly when the Secret is not there, which is the fault that sent the env here.
    readable = _compose_recovery()
    unreadable = _compose_recovery(catalog=fake_secret_catalog(None))

    assert CATALOG_SECRET_NAME not in json.dumps(readable.pod)
    assert unreadable.pod == readable.pod
    assert unreadable.config_map(None) == readable.config_map(None)


def test_the_floor_is_unrefusable_by_the_catalog_validator() -> None:
    # `compose_recovery` composes the floor THROUGH `compose`, so slice 153's validator runs over it
    # like any other manifest — with `catalog_names=frozenset()`, the emptiest set there is. The
    # floor must still compose: an unusable catalog is one of the faults that routes here, so a
    # validator the floor could trip would refuse the environment in the very case recovery exists
    # for, and there is no second floor to fall back to.
    empty = _compose_recovery(catalog=fake_secret_catalog(()))
    assert empty.pod["metadata"]["name"] == ENV_ID
    # ...and the floor names nothing catalog-backed for the validator to check in the first place.
    floor = recovery_manifest("pvginkel/DesignAssistant")
    assert (floor.profile, floor.services, floor.tools, floor.secrets) == (None, [], [], {})


def test_the_recovery_shape_follows_the_deployments_default_profile() -> None:
    # The one thing the floor DOES read from deployment values — image and resources — is read
    # through the default profile, so a deployment that changes it moves the recovery pod with it
    # (and a deployment that breaks it reds this test rather than the safety net).
    config_dict = copy.deepcopy(SAMPLE_CONFIG)
    config_dict["profiles"]["claude-dev"]["mainContainer"]["image"] = "registry:5000/other:v9"
    config_dict["profiles"]["claude-dev"]["mainContainer"]["resources"] = {
        "limits": {"memory": "3Gi"}
    }

    dev = _compose_recovery(config_dict=config_dict).pod["spec"]["containers"][0]

    assert dev["image"] == "registry:5000/other:v9"
    assert dev["resources"]["limits"]["memory"] == "3Gi"


# --- slice 170: the sshd transport (V02/V06/V12/V25) --------------------------------------
#
# Deployment-wide and switched by `controllerConfig.sshd.enabled`, not by a manifest key, so every
# assertion below is written against a config that opts in — SAMPLE_CONFIG stays sshd-less so the
# port-less→no-Service and dev-mount-order tests keep asserting the transport-free shape.


def _compose_sshd(manifest_dict=None, *, config_block=None):
    """Compose against SAMPLE_CONFIG augmented with the sshd block (slice 170), mirroring
    ``_compose_samba``. Pass ``config_block`` for the key-list cases, ``manifest_dict`` for the
    port-less / collision ones."""
    return _compose_manifest(
        manifest_dict if manifest_dict is not None else SAMPLE_MANIFEST,
        config_dict={**SAMPLE_CONFIG, "sshd": config_block or SSHD_CONFIG_BLOCK},
    )


def test_sshd_block_composed_into_env_json() -> None:
    # V12/V06: an enabled deployment composes the worker's sshd block on EVERY env — the IN-POD
    # listener (never the 22 the Service publishes) and the configured keys verbatim. No host: the
    # controller builds the deep link, on the one it has when the link is followed.
    env = json.loads(_compose_sshd().config_map(None)["data"]["env.json"])
    assert env["sshd"] == {
        "port": 44522,
        "authorizedKeys": SSHD_CONFIG_BLOCK["authorizedKeys"],
    }


def test_sshd_authorized_keys_pass_through_verbatim() -> None:
    # V06: authorizedKeys is the whole user-auth story and the composer is a conduit — every line
    # reaches the worker in order, byte for byte, with no parsing or normalization.
    keys = [
        "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAfirst pvginkel@workstation",
        "ssh-rsa AAAAB3NzaC1yc2Esecond  pvginkel@laptop",
    ]
    env = json.loads(
        _compose_sshd(config_block={**SSHD_CONFIG_BLOCK, "authorizedKeys": keys}).config_map(None)[
            "data"
        ]["env.json"]
    )
    assert env["sshd"]["authorizedKeys"] == keys


def test_no_sshd_block_in_env_json_when_disabled() -> None:
    # The absent block is the wire signal the worker reads for "capability not composed" (409 on
    # both routes, state disabled). The stock sshd-less SAMPLE_CONFIG composes it as null.
    env = json.loads(_compose().config_map(None)["data"]["env.json"])
    assert env["sshd"] is None


def test_sshd_service_port_22_targets_the_in_pod_listener() -> None:
    # V02: the Service publishes 22/TCP named 'ssh' onto the in-pod 44522 — the remap that keeps
    # every pod process off a privileged port — additive to the app and service ports.
    composed = _compose_sshd()
    ports = {p["name"]: p for p in composed.service["spec"]["ports"]}
    assert ports["ssh"] == {
        "name": "ssh",
        "port": 22,
        "targetPort": 44522,
        "protocol": "TCP",
    }
    assert "web" in ports  # app port still present
    assert "minio-9000" in ports  # opted-in service port still present


def test_sshd_declares_its_listener_on_the_dev_container() -> None:
    # V02: the dev container declares the in-pod listener beside the control port — the parity the
    # samba sidecar carries for 445 — and declares it only where the transport is composed.
    dev = _compose_sshd().pod["spec"]["containers"][0]
    assert {"containerPort": 44522, "name": "ssh"} in dev["ports"]
    assert all(p["name"] != "ssh" for p in _compose().pod["spec"]["containers"][0]["ports"])


def test_sshd_port_makes_portless_env_get_service() -> None:
    # §4.4: whenever sshd is enabled the env must be reachable, so the port-less shortcut no longer
    # applies — a port-less env gets a Service carrying just the ssh port, DNS annotation attached
    # (so <env-id>.home:22 resolves from the day the env is created).
    composed = _compose_sshd({"cwd": "Animals", "capabilities": {"github": "rw"}})
    assert composed.service is not None
    assert composed.service["spec"]["ports"] == [
        {"name": "ssh", "port": 22, "targetPort": 44522, "protocol": "TCP"}
    ]
    assert (
        composed.service["metadata"]["annotations"]["dns.webathome.org/hostname"]
        == f"{ENV_ID}.home"
    )


def test_sshd_service_port_name_collision_rejected() -> None:
    # An app port literally named 'ssh' with sshd enabled collides with the infra port name:
    # _reject_colliding_service_ports raises ManifestInvalid rather than emitting two Service ports
    # (and two dev-container ports) named 'ssh' for the apiserver to reject opaquely.
    manifest = {**SAMPLE_MANIFEST, "ports": [{"name": "ssh", "port": 5000, "type": "tcp"}]}
    with pytest.raises(ManifestInvalid):
        _compose_sshd(manifest)


def test_sshd_volume_is_memory_backed_and_capped() -> None:
    # V25: the host private key is rendered into a tmpfs, never onto node disk — medium Memory with
    # an explicit sizeLimit, per-pod, never a hostPath.
    vols = {v["name"]: v for v in _compose_sshd().pod["spec"]["volumes"]}
    assert vols["sshd"] == {
        "name": "sshd",
        "emptyDir": {"medium": "Memory", "sizeLimit": "1Mi"},
    }


def test_sshd_volume_mounted_on_dev_container_at_fixed_path() -> None:
    # The worker's render target: writable (it is the sole writer), no subPath, at the fixed
    # literal the capability opens its files under.
    dev = _compose_sshd().pod["spec"]["containers"][0]
    mount = next(m for m in dev["volumeMounts"] if m["name"] == "sshd")
    assert mount == {"name": "sshd", "mountPath": "/run/kubecoder-sshd"}


def test_sshd_volume_mounted_only_on_the_dev_container() -> None:
    # V25 crux: no init container, no service/tool sidecar and no parity sidecar mounts the sshd
    # volume at any path — asserted against a manifest that composes tool + toolchain sidecars, so
    # the parity mount set is genuinely exercised. That is what the dedicated volume buys over
    # run-kubecoder, which every parity sidecar mounts read-only.
    manifest = {**SAMPLE_MANIFEST, "tools": [_TOOL_RENAMED, {"use": "esp-idf"}]}
    pod = _compose_sshd(manifest).pod
    dev = pod["spec"]["containers"][0]
    assert any(m["name"] == "sshd" for m in dev["volumeMounts"])
    others = pod["spec"].get("initContainers", []) + pod["spec"]["containers"][1:]
    assert len(others) > 3  # minio + postgres + home-seed + the two tool sidecars
    for container in others:
        assert all(m["name"] != "sshd" for m in container.get("volumeMounts", [])), container[
            "name"
        ]


def test_no_pod_mounts_kubecoders_own_files() -> None:
    # The host key that every env shares where no CA signs one lives in <zfs-host>/system, beside
    # the minted client credentials. Of that folder a pod mounts the shared home and nothing else,
    # so no hostPath is the folder itself or a folder above it.
    config = {**SAMPLE_CONFIG, "sshd": SSHD_CONFIG_BLOCK, "samba": SAMBA_CONFIG_BLOCK}
    volumes = _compose_manifest(SAMPLE_MANIFEST, config_dict=config).pod["spec"]["volumes"]
    mounted = [PurePosixPath(v["hostPath"]["path"]) for v in volumes if "hostPath" in v]

    system = PurePosixPath("/zpool-dev/system")
    assert [path for path in mounted if path.is_relative_to(system)] == [system / "home"]
    assert not [path for path in mounted if system.is_relative_to(path)]


def test_sshd_leaves_run_kubecoder_alone() -> None:
    # V25's other half: /run/kubecoder keeps its present job and gains nothing SSH-related — still
    # the node-backed emptyDir every parity sidecar mounts read-only, at a path disjoint from the
    # sshd volume's.
    pod = _compose_sshd().pod
    vols = {v["name"]: v for v in pod["spec"]["volumes"]}
    assert vols["run-kubecoder"] == {"name": "run-kubecoder", "emptyDir": {}}
    dev_mounts = {m["name"]: m["mountPath"] for m in pod["spec"]["containers"][0]["volumeMounts"]}
    assert dev_mounts["run-kubecoder"] == "/run/kubecoder"
    assert not dev_mounts["sshd"].startswith("/run/kubecoder/")


def test_no_sshd_composition_when_disabled() -> None:
    # The stock sshd-less SAMPLE_CONFIG composes NO sshd volume, NO dev mount and NO Service port —
    # a deployment that has not enabled the transport gets exactly the pod it got before.
    composed = _compose()
    assert all(v["name"] != "sshd" for v in composed.pod["spec"]["volumes"])
    dev = composed.pod["spec"]["containers"][0]
    assert all(m["name"] != "sshd" for m in dev["volumeMounts"])
    assert all(p["name"] != "ssh" for p in composed.service["spec"]["ports"])


# --- slice 201: the exposure DNS suffix -------------------------------------------------


def test_configured_dns_suffix_reaches_every_composed_name() -> None:
    # The names composition mints from the suffix, all under one non-default value: the env
    # Service's hostname annotation, the host and the name in the env's own file, and the front
    # Service's server-name. No composed object carries a `.home` of its own.
    composed = _compose_manifest(
        _offloaded_manifest([{"name": "web", "port": 5000, "type": "http", "sslOffload": True}]),
        config_dict={
            **SAMPLE_CONFIG,
            "sshd": SSHD_CONFIG_BLOCK,
            "exposure": {**SAMPLE_CONFIG["exposure"], "dnsSuffix": "envs.example.test"},
        },
    )
    host = f"{ENV_ID}.envs.example.test"

    assert composed.service["metadata"]["annotations"] == {"dns.webathome.org/hostname": host}
    env = json.loads(composed.config_map(None)["data"]["env.json"])
    assert (env["host"], env["dnsName"]) == (host, host)
    assert (
        composed.front_services[0]["metadata"]["annotations"]["nginx.webathome.org/server-name"]
        == f"web.{host}"
    )


# --- slice 201: the exposure annotation templates ----------------------------------------


_EXTERNAL_DNS_EXPOSURE = {
    "dnsSuffix": "envs.example.test",
    "serviceAnnotations": {
        "external-dns.alpha.kubernetes.io/hostname": "{host}",
        "external-dns.alpha.kubernetes.io/ttl": "60",
    },
    "frontServiceAnnotations": {
        "traefik.ingress.kubernetes.io/router.rule": "Host(`{host}:{port}`)"
    },
}


def test_configured_annotation_templates_reach_both_service_kinds() -> None:
    # A deployment speaking another provider's vocabulary gets exactly its own keys on both
    # Service kinds — no webathome key survives composition — with {host} the Service's own DNS
    # name and {port} the offloaded port number.
    composed = _compose_manifest(
        _offloaded_manifest([{"name": "web", "port": 5000, "type": "http", "sslOffload": True}]),
        config_dict={**SAMPLE_CONFIG, "exposure": _EXTERNAL_DNS_EXPOSURE},
    )
    assert composed.service["metadata"]["annotations"] == {
        "external-dns.alpha.kubernetes.io/hostname": f"{ENV_ID}.envs.example.test",
        "external-dns.alpha.kubernetes.io/ttl": "60",
    }
    assert composed.front_services[0]["metadata"]["annotations"] == {
        "traefik.ingress.kubernetes.io/router.rule": (
            f"Host(`web.{ENV_ID}.envs.example.test:5000`)"
        )
    }


def test_an_exposure_block_naming_no_annotations_mints_annotation_free_services() -> None:
    # Front Services are still minted for every offloaded port — their existence is the mechanism
    # — but a deployment that configures no annotation gets none.
    composed = _compose_manifest(
        _offloaded_manifest([{"name": "web", "port": 5000, "type": "http", "sslOffload": True}]),
        config_dict={
            **SAMPLE_CONFIG,
            "exposure": {"dnsSuffix": "envs.example.test"},
        },
    )
    assert composed.service["metadata"]["annotations"] == {}
    assert len(composed.front_services) == 1
    assert composed.front_services[0]["metadata"]["annotations"] == {}


# --- no DNS suffix: the env is reached at its address --------------------------------------


@pytest.mark.parametrize("address", ["192.0.2.37", None])
def test_without_a_suffix_the_env_file_states_the_address_it_is_composed_for(
    address: str | None,
) -> None:
    # The pod's own picture of itself: the host and every link at the address, and no name. Without
    # an address the host and the links are null. With a suffix the address changes nothing.
    manifest = {
        **SAMPLE_MANIFEST,
        "ports": [
            {"name": "web", "port": 5000, "type": "http"},
            {"name": "app", "port": 5443, "type": "https"},
            {"name": "camera", "port": 5001, "type": "http", "sslOffload": True},
            {"name": "raw", "port": 6000, "type": "tcp"},
        ],
    }

    def env_file(exposure: dict) -> dict:
        composed = _compose_manifest(manifest, config_dict={**SAMPLE_CONFIG, "exposure": exposure})
        return json.loads(composed.config_map(address)["data"]["env.json"])

    def links(env: dict) -> dict[str, str | None]:
        minio = next(s for s in env["services"] if s["name"] == "minio")
        return {
            **{p["name"]: p["url"] for p in env["ports"]},
            "minio": minio["exposedPorts"][0]["url"],
        }

    env = env_file({})
    assert (env["host"], env["dnsName"]) == (address, None)
    assert links(env) == {
        "web": address and f"http://{address}:5000",
        "app": address and f"https://{address}:5443",
        "camera": address and f"https://{address}:5001",
        "raw": None,
        "minio": address and f"http://{address}:9000",
    }

    named = env_file({**SAMPLE_CONFIG["exposure"], "dnsSuffix": "envs.example.com"})
    name = f"{ENV_ID}.envs.example.com"
    assert (named["host"], named["dnsName"]) == (name, name)
    assert links(named)["camera"] == f"https://camera.{name}"


def test_without_a_suffix_an_annotation_that_names_no_host_is_still_stamped() -> None:
    # The front Service an offloaded port gets is there as ever, and both maps reach their Services.
    composed = _compose_manifest(
        _offloaded_manifest([{"name": "web", "port": 5000, "type": "http", "sslOffload": True}]),
        config_dict={
            **SAMPLE_CONFIG,
            "exposure": {
                "serviceAnnotations": {"example.com/pool": "envs"},
                "frontServiceAnnotations": {"example.com/target-port": "{port}"},
            },
        },
    )
    assert composed.service["metadata"]["annotations"] == {"example.com/pool": "envs"}
    assert [s["metadata"]["annotations"] for s in composed.front_services] == [
        {"example.com/target-port": "5000"}
    ]


# --- slice 213: the fleetAdmin capability (R1) -------------------------------------------
#
# The two-key switch on the image builder's footing: the DEPLOYMENT half is what the chart passed
# the controller (`Settings.fleet_adapter`), the manifest half is `capabilities.fleetAdmin`. Every
# assertion below is written against one half or the other so neither can quietly become the whole
# gate.

_FLEET_MANIFEST = {
    **SAMPLE_MANIFEST,
    "capabilities": {**SAMPLE_MANIFEST["capabilities"], "fleetAdmin": True},
}
_FLEET_ADAPTER = FleetAdapter(
    url="http://kubecoder-mcp:8080/mcp", secret_name="kubecoder-mcp-auth-token"
)


def _compose_fleet(manifest_dict=None):
    """Compose an environment that gets fleet reach: both halves, because either alone gets none."""
    return _compose_manifest(
        manifest_dict if manifest_dict is not None else _FLEET_MANIFEST,
        fleet_adapter=_FLEET_ADAPTER,
    )


def test_fleet_admin_is_a_built_in_not_a_deployment_grant() -> None:
    # SAMPLE_CONFIG declares its kubeconfigs grants under other names entirely, and an undeclared
    # grant name is refused (the test above) — yet this key composes. That is what "built-in"
    # means: no deployment declaration stands behind it, because the field is the manifest model's
    # own and so never reaches the free-form grant set the controller checks against `kubeconfigs`.
    manifest = Manifest.model_validate(_FLEET_MANIFEST)
    assert manifest.capabilities.fleet_admin is True
    assert "fleetAdmin" not in manifest.capabilities.grants
    assert _compose_manifest(_FLEET_MANIFEST).config_map(None) is not None


def test_fleet_admin_is_off_by_default() -> None:
    # A repository that says nothing about the capability asks for nothing.
    assert Manifest.model_validate(SAMPLE_MANIFEST).capabilities.fleet_admin is False


def test_fleet_reach_puts_the_endpoint_and_the_bearer_on_the_dev_container() -> None:
    # The endpoint as a PLAIN value and the bearer by `secretKeyRef` against the adapter's own
    # Secret under the key both repos hold constant — never the catalog Secret, and never the
    # bearer's value in the pod spec.
    env = _dev_env_map(_compose_fleet())
    assert env[FLEET_ADAPTER_URL_ENV] == {
        "name": FLEET_ADAPTER_URL_ENV,
        "value": "http://kubecoder-mcp:8080/mcp",
    }
    assert env[FLEET_ADAPTER_TOKEN_ENV_VAR]["valueFrom"]["secretKeyRef"] == {
        "name": "kubecoder-mcp-auth-token",
        "key": FLEET_ADAPTER_SECRET_KEY,
    }
    assert "value" not in env[FLEET_ADAPTER_TOKEN_ENV_VAR]


def test_fleet_reach_is_the_dev_containers_alone() -> None:
    # D136: Claude runs only in the dev container, so no tool and no service sidecar carries either
    # variable — the credential's blast radius is one container.
    composed = _compose_fleet(
        {**_FLEET_MANIFEST, "tools": [_TOOL_RENAMED, {"use": "esp-idf"}]},
    )
    fleet_vars = {FLEET_ADAPTER_URL_ENV, FLEET_ADAPTER_TOKEN_ENV_VAR}
    assert fleet_vars <= set(_dev_env_names(composed))
    for name in ("esp-idf-tool", "esp-idf", "minio", "postgres", HOME_SEED_NAME):
        env_names = {e["name"] for e in _sidecar(composed, name).get("env", [])}
        assert env_names.isdisjoint(fleet_vars), name


def test_fleet_reach_hands_the_policy_render_the_endpoint_and_never_the_bearer() -> None:
    # The render writes the endpoint into the registration, so it gets the dev container's own
    # entry for it, after the manual's address; the registration only NAMES the bearer's variable,
    # so the init carries no Secret-backed value at all.
    composed = _compose_fleet()
    dev_env = _dev_env_map(composed)
    render = _sidecar(composed, POLICY_RENDER_NAME)
    assert render["env"] == [dev_env["KUBECODER_MANUAL_URL"], dev_env[FLEET_ADAPTER_URL_ENV]]
    assert all(set(entry) == {"name", "value"} for entry in render["env"])
    assert "envFrom" not in render
    # ...and that is the whole difference from an environment without fleet reach.
    assert {**render, "env": render["env"][:1]} == _sidecar(_compose(), POLICY_RENDER_NAME)


def test_fleet_admin_worker_flag_follows_the_composed_variables() -> None:
    # The worker gates its adapter registration off this flag, so it must be true exactly where the
    # dev container carries the credential to reach the adapter.
    env = json.loads(_compose_fleet().config_map(None)["data"]["env.json"])
    assert env["fleetAdmin"] is True


@pytest.mark.parametrize(
    ("manifest_dict", "fleet_adapter", "why"),
    [
        (_FLEET_MANIFEST, None, "the deployment cannot provide"),
        (SAMPLE_MANIFEST, _FLEET_ADAPTER, "the environment did not ask"),
        (
            {
                **SAMPLE_MANIFEST,
                "capabilities": {**SAMPLE_MANIFEST["capabilities"], "fleetAdmin": False},
            },
            _FLEET_ADAPTER,
            "the environment said false",
        ),
        (SAMPLE_MANIFEST, None, "neither half"),
    ],
)
def test_no_fleet_reach_unless_both_halves_are_present(manifest_dict, fleet_adapter, why) -> None:
    # Either half alone is the same "no fleet reach" story as neither: no endpoint, no bearer and a
    # false present-flag, so the worker registers nothing rather than an adapter it cannot dial.
    composed = _compose_manifest(manifest_dict, fleet_adapter=fleet_adapter)
    assert FLEET_ADAPTER_URL_ENV not in _dev_env_names(composed), why
    assert FLEET_ADAPTER_TOKEN_ENV_VAR not in _dev_env_names(composed), why
    render_env = {e["name"] for e in _sidecar(composed, POLICY_RENDER_NAME)["env"]}
    assert render_env == {"KUBECODER_MANUAL_URL"}, why
    assert (
        json.loads(composed.config_map(None)["data"]["env.json"]).get("fleetAdmin") is not True
    ), why


def test_fleet_reach_refuses_nothing() -> None:
    # D199, not D208: an environment asking for a capability this deployment cannot provide still
    # COMPOSES — the refusal shape a missing `github-rw` takes is deliberately not taken here. The
    # warning that names the deployment lives on the projection (see test_store.py).
    composed = _compose_manifest(_FLEET_MANIFEST, fleet_adapter=None)
    assert composed.pod["spec"]["containers"][0]["args"] == ["/opt/kubecoder/bin/worker"]


# --- slice 232: the deployment-wide catalog secrets --------------------------------------

_JENKINS_KEYS = (*SAMPLE_CATALOG_KEYS, "jenkins-token")


def _deployment_secrets_config(secrets: dict[str, str]) -> dict:
    return {**SAMPLE_CONFIG, "secrets": secrets}


def _compose_deployment_secrets(manifest_dict=None, *, secrets=None, catalog=None):
    return _compose_manifest(
        manifest_dict if manifest_dict is not None else SAMPLE_MANIFEST,
        config_dict=_deployment_secrets_config(
            secrets if secrets is not None else {"JENKINS_TOKEN": "jenkins-token"}
        ),
        catalog=catalog if catalog is not None else fake_secret_catalog(_JENKINS_KEYS),
    )


def _catalog_entry(env_var: str, key: str) -> dict:
    return {
        "name": env_var,
        "valueFrom": {"secretKeyRef": {"name": CATALOG_SECRET_NAME, "key": key}},
    }


def test_a_deployment_wide_secret_reaches_the_dev_container_by_reference() -> None:
    # R1: nothing in the repo's manifest names it, and the dev container carries it — by
    # secretKeyRef against the configured catalog Secret, never a copied value (D031).
    assert "JENKINS_TOKEN" not in SAMPLE_MANIFEST.get("secrets", {})
    composed = _compose_deployment_secrets()
    assert _dev_env_map(composed)["JENKINS_TOKEN"] == _catalog_entry(
        "JENKINS_TOKEN", "jenkins-token"
    )
    # ...and it rides beside the manifest's own secrets, which still land last
    assert _dev_env_names(composed)[-2:] == ["JENKINS_TOKEN", "OPENAI_API_KEY"]


def test_one_catalog_key_under_several_variables_reaches_the_dev_container_as_each() -> None:
    composed = _compose_deployment_secrets(
        secrets={"JENKINS_TOKEN": "jenkins-token", "JENKINS_API_TOKEN": "jenkins-token"}
    )
    env = _dev_env_map(composed)
    assert env["JENKINS_TOKEN"] == _catalog_entry("JENKINS_TOKEN", "jenkins-token")
    assert env["JENKINS_API_TOKEN"] == _catalog_entry("JENKINS_API_TOKEN", "jenkins-token")


def test_the_repos_secrets_entry_wins_over_the_deployments() -> None:
    # The ruling: a repo still naming the variable (this repo's `JENKINS_TOKEN: jenkins-token`
    # between the prd roll and the fleet cleanup) keeps working, with its own entry, and no refusal.
    composed = _compose_deployment_secrets(
        {**SAMPLE_MANIFEST, "secrets": {"JENKINS_TOKEN": "openai-api-key"}}
    )
    assert _dev_env_names(composed).count("JENKINS_TOKEN") == 1
    assert _dev_env_map(composed)["JENKINS_TOKEN"] == _catalog_entry(
        "JENKINS_TOKEN", "openai-api-key"
    )


def test_the_repos_plain_env_entry_wins_over_the_deployments() -> None:
    composed = _compose_deployment_secrets(
        {**SAMPLE_MANIFEST, "env": [{"name": "JENKINS_TOKEN", "value": "plain"}]}
    )
    assert _dev_env_names(composed).count("JENKINS_TOKEN") == 1
    assert _dev_env_map(composed)["JENKINS_TOKEN"] == {"name": "JENKINS_TOKEN", "value": "plain"}


def test_the_repos_declaration_drops_only_its_own_name() -> None:
    composed = _compose_deployment_secrets(
        {**SAMPLE_MANIFEST, "secrets": {"JENKINS_TOKEN": "jenkins-token"}},
        secrets={"JENKINS_TOKEN": "jenkins-token", "JENKINS_API_TOKEN": "jenkins-token"},
    )
    assert _dev_env_map(composed)["JENKINS_API_TOKEN"] == _catalog_entry(
        "JENKINS_API_TOKEN", "jenkins-token"
    )


def test_deployment_wide_secrets_reach_no_sidecar() -> None:
    # Dev container only, like a manifest's `secrets`: no service sidecar (a secrets-declaring one
    # included), inline tool, catalog toolchain or init container gains the variable.
    config_dict = copy.deepcopy(_deployment_secrets_config({"JENKINS_TOKEN": "jenkins-token"}))
    config_dict["services"]["gitproxy"] = copy.deepcopy(SECRET_SERVICE_BLOCK)
    composed = _compose_manifest(
        {
            **SAMPLE_MANIFEST,
            "services": [*SAMPLE_MANIFEST["services"], "gitproxy"],
            "tools": [_TOOL_RENAMED, {"use": "esp-idf"}],
        },
        config_dict=config_dict,
        catalog=fake_secret_catalog(_JENKINS_KEYS),
    )
    assert "JENKINS_TOKEN" in _dev_env_names(composed)
    init_names = {c["name"] for c in composed.pod["spec"]["initContainers"]}
    assert {"gitproxy", "esp-idf", "esp-idf-tool"} <= init_names
    for container in composed.pod["spec"]["initContainers"]:
        names = {e["name"] for e in container.get("env", [])}
        assert "JENKINS_TOKEN" not in names, container["name"]
    assert "jenkins-token" not in json.dumps(composed.pod["spec"]["initContainers"])


def test_deployment_wide_secret_keys_are_required_of_the_catalog() -> None:
    config = ControllerConfig.model_validate(
        _deployment_secrets_config({"JENKINS_TOKEN": "jenkins-token", "OTHER": "other-key"})
    )
    assert required_catalog_keys(config) == SAMPLE_REQUIRED_KEYS | {"jenkins-token", "other-key"}


def test_a_missing_deployment_wide_key_makes_the_catalog_unavailable() -> None:
    # Ruling D1: no lenient skip. The catalog missing the key is a deployment fault — the
    # CatalogUnavailable every env's transition refuses on — naming the key, whatever this env's
    # manifest says (here it names none of it).
    with pytest.raises(CatalogUnavailable) as exc:
        _compose_deployment_secrets(catalog=fake_secret_catalog(SAMPLE_CATALOG_KEYS))
    assert "jenkins-token" in str(exc.value)
    assert not isinstance(exc.value, ManifestInvalid)


def test_a_missing_deployment_wide_key_is_required_even_when_the_repo_declares_the_name() -> None:
    # Required of the catalog as a whole, not of what one env happens to receive.
    with pytest.raises(CatalogUnavailable, match="jenkins-token"):
        _compose_deployment_secrets(
            {**SAMPLE_MANIFEST, "env": [{"name": "JENKINS_TOKEN", "value": "plain"}]},
            catalog=fake_secret_catalog(SAMPLE_CATALOG_KEYS),
        )


@pytest.mark.parametrize("catalog_keys", [_JENKINS_KEYS, None, ()])
def test_the_recovery_floor_carries_no_deployment_wide_secret(catalog_keys) -> None:
    # The floor is composed against an empty catalog set, so it references no catalog key — with
    # the catalog whole, absent, or empty alike — and is the same pod as a deployment without the
    # map composes.
    composed = _compose_recovery(
        config_dict=_deployment_secrets_config({"JENKINS_TOKEN": "jenkins-token"}),
        catalog=fake_secret_catalog(catalog_keys),
    )
    assert "JENKINS_TOKEN" not in _dev_env_names(composed)
    assert CATALOG_SECRET_NAME not in json.dumps(composed.pod)
    assert composed.pod == _compose_recovery().pod


# --- slice 236: the deployment-wide plain environment ------------------------------------

_JENKINS_URL = "https://jenkins.example"


def _compose_deployment_env(manifest_dict=None, *, env=None, secrets=None):
    config_dict = {
        **SAMPLE_CONFIG,
        "env": env if env is not None else {"JENKINS_URL": _JENKINS_URL},
        "secrets": secrets or {},
    }
    return _compose_manifest(
        manifest_dict if manifest_dict is not None else SAMPLE_MANIFEST,
        config_dict=config_dict,
        catalog=fake_secret_catalog(_JENKINS_KEYS),
    )


def test_a_deployment_wide_plain_value_reaches_the_dev_container_as_a_value() -> None:
    # Nothing in the repo's manifest names it, and the dev container carries it as a plain value —
    # no Secret reference.
    composed = _compose_deployment_env()
    assert _dev_env_map(composed)["JENKINS_URL"] == {"name": "JENKINS_URL", "value": _JENKINS_URL}


def test_deployment_wide_plain_values_sit_between_the_user_env_and_the_secret_refs() -> None:
    composed = _compose_deployment_env(
        {**SAMPLE_MANIFEST, "env": [{"name": "REPO_ONLY", "value": "r"}]},
        env={"JENKINS_URL": _JENKINS_URL, "JENKINS_ROOT": "/"},
        secrets={"JENKINS_TOKEN": "jenkins-token"},
    )
    assert _dev_env_names(composed)[-5:] == [
        "REPO_ONLY",
        "JENKINS_URL",
        "JENKINS_ROOT",
        "JENKINS_TOKEN",
        "OPENAI_API_KEY",
    ]


def test_the_repos_plain_env_entry_wins_over_the_deployments_plain_value() -> None:
    composed = _compose_deployment_env(
        {**SAMPLE_MANIFEST, "env": [{"name": "JENKINS_URL", "value": "https://mine"}]}
    )
    assert _dev_env_names(composed).count("JENKINS_URL") == 1
    assert _dev_env_map(composed)["JENKINS_URL"] == {"name": "JENKINS_URL", "value": "https://mine"}


def test_the_repos_secrets_entry_wins_over_the_deployments_plain_value() -> None:
    composed = _compose_deployment_env(
        {**SAMPLE_MANIFEST, "secrets": {"JENKINS_URL": "jenkins-token"}}
    )
    assert _dev_env_names(composed).count("JENKINS_URL") == 1
    assert _dev_env_map(composed)["JENKINS_URL"] == _catalog_entry("JENKINS_URL", "jenkins-token")


def test_the_repos_declaration_drops_only_its_own_plain_name() -> None:
    composed = _compose_deployment_env(
        {**SAMPLE_MANIFEST, "env": [{"name": "JENKINS_URL", "value": "https://mine"}]},
        env={"JENKINS_URL": _JENKINS_URL, "JENKINS_ROOT": "/"},
    )
    assert _dev_env_map(composed)["JENKINS_ROOT"] == {"name": "JENKINS_ROOT", "value": "/"}


def test_deployment_wide_plain_values_reach_no_sidecar() -> None:
    config_dict = copy.deepcopy({**SAMPLE_CONFIG, "env": {"JENKINS_URL": _JENKINS_URL}})
    config_dict["services"]["gitproxy"] = copy.deepcopy(SECRET_SERVICE_BLOCK)
    composed = _compose_manifest(
        {
            **SAMPLE_MANIFEST,
            "services": [*SAMPLE_MANIFEST["services"], "gitproxy"],
            "tools": [_TOOL_RENAMED, {"use": "esp-idf"}],
        },
        config_dict=config_dict,
        catalog=fake_secret_catalog(_JENKINS_KEYS),
    )
    assert "JENKINS_URL" in _dev_env_names(composed)
    init_names = {c["name"] for c in composed.pod["spec"]["initContainers"]}
    assert {"gitproxy", "esp-idf", "esp-idf-tool"} <= init_names
    assert _JENKINS_URL not in json.dumps(composed.pod["spec"]["initContainers"])


def test_the_recovery_floor_carries_the_deployment_wide_plain_values() -> None:
    # A plain value references no catalog key, so the floor — composed against an empty catalog
    # set — carries it like the default profile's own env.
    composed = _compose_recovery(
        config_dict={**SAMPLE_CONFIG, "env": {"JENKINS_URL": _JENKINS_URL}},
        catalog=fake_secret_catalog(None),
    )
    assert _dev_env_map(composed)["JENKINS_URL"] == {"name": "JENKINS_URL", "value": _JENKINS_URL}
    assert CATALOG_SECRET_NAME not in json.dumps(composed.pod)


# --- secretFiles: catalog keys delivered as files (slice 230) ----------------------------------

_VAULT_KEY = "ansible-vault-password"
_SECRET_FILES_CATALOG_KEYS = (*SAMPLE_CATALOG_KEYS, _VAULT_KEY)
# Every container class a pod composes: the dev container, both tool-parity flavours, the two
# catalog services, samba, the image builder and home-seed. `secrets` is emptied so no key is also
# one of the env's own variables.
_SECRET_FILES_MANIFEST = {
    **SAMPLE_MANIFEST,
    "secrets": {},
    "secretFiles": [_VAULT_KEY, "openai-api-key"],
    "tools": [_TOOL_RENAMED, {"use": "esp-idf"}],
    "imageBuilder": True,
}


def _compose_secret_files(manifest_dict=None):
    return _compose_manifest(
        manifest_dict if manifest_dict is not None else _SECRET_FILES_MANIFEST,
        config_dict={
            **SAMPLE_CONFIG,
            "samba": SAMBA_CONFIG_BLOCK,
            "kaniko": IMAGE_BUILDER_CONFIG_BLOCK,
        },
        catalog=fake_secret_catalog(_SECRET_FILES_CATALOG_KEYS),
    )


def _all_containers(composed) -> list[dict]:
    spec = composed.pod["spec"]
    return [*spec["initContainers"], *spec["containers"]]


def test_secret_files_are_one_catalog_secret_volume_at_mode_0440() -> None:
    # V08/V10: one Secret volume over the catalog Secret selecting exactly the listed keys, each
    # file named after its key. 0440 under the pod's fsGroup: the kubelet writes the files as root
    # and gives their group to the env uid, the only way the non-root env user can read them.
    composed = _compose_secret_files()
    assert _kube_volumes(composed)[SECRET_FILES_VOLUME_NAME] == {
        "name": SECRET_FILES_VOLUME_NAME,
        "secret": {
            "secretName": CATALOG_SECRET_NAME,
            "items": [
                {"key": _VAULT_KEY, "path": _VAULT_KEY},
                {"key": "openai-api-key", "path": "openai-api-key"},
            ],
            "defaultMode": 0o440,
        },
    }
    security = composed.pod["spec"]["securityContext"]
    assert security["fsGroup"] == security["runAsUser"] == 1000


def test_secret_files_reach_the_dev_container_and_every_tool_sidecar_only() -> None:
    # V08/V10: the whole directory, read-only, with no subPath (a rotated key reaches the running
    # pod), on the dev container and both tool-parity flavours — and on no catalog service, samba,
    # image builder, policy-render or home-seed, all of which this pod composes.
    composed = _compose_secret_files()
    dev_name = composed.pod["spec"]["containers"][0]["name"]
    expected = {"name": SECRET_FILES_VOLUME_NAME, "mountPath": "/run/secrets", "readOnly": True}
    carriers = {}
    for container in _all_containers(composed):
        mounts = [
            m for m in container.get("volumeMounts", []) if m["name"] == SECRET_FILES_VOLUME_NAME
        ]
        if mounts:
            carriers[container["name"]] = mounts
    assert carriers == {name: [expected] for name in (dev_name, "esp-idf-tool", "esp-idf")}
    others = {c["name"] for c in _all_containers(composed)} - set(carriers)
    assert others == {
        "minio",
        "postgres",
        "samba",
        IMAGE_BUILDER_CONTAINER_NAME,
        POLICY_RENDER_NAME,
        HOME_SEED_NAME,
    }


def test_a_secret_files_key_sets_no_variable_and_tells_the_worker_nothing() -> None:
    # V09: listing keys adds no variable to any container, and the env-config the worker reads is
    # the one the same manifest composes without them.
    without = {k: v for k, v in _SECRET_FILES_MANIFEST.items() if k != "secretFiles"}
    with_files = _compose_secret_files()
    bare = _compose_secret_files(without)

    def envs(composed) -> dict[str, list]:
        return {c["name"]: c.get("env", []) for c in _all_containers(composed)}

    assert envs(with_files) == envs(bare)
    assert _VAULT_KEY not in json.dumps(envs(with_files))
    assert with_files.config_map(None) == bare.config_map(None)


def test_a_manifest_without_secret_files_composes_no_secret_files_volume() -> None:
    composed = _compose()
    assert SECRET_FILES_VOLUME_NAME not in _kube_volumes(composed)
    assert not any(
        m["name"] == SECRET_FILES_VOLUME_NAME
        for container in _all_containers(composed)
        for m in container.get("volumeMounts", [])
    )


def test_a_secret_files_key_leaves_deployment_and_capability_variables_for_it() -> None:
    # Q1 ruling: the no-variable promise covers the env's own `secrets:` only. The deployment-wide
    # `controllerConfig.secrets` entry and the `github: rw` GH_TOKEN for the same catalog keys are
    # still projected, beside the files.
    composed = _compose_deployment_secrets(
        {**SAMPLE_MANIFEST, "secretFiles": ["jenkins-token", "github-rw"]}
    )
    env = {e["name"]: e for e in composed.pod["spec"]["containers"][0]["env"]}
    assert env["JENKINS_TOKEN"]["valueFrom"]["secretKeyRef"]["key"] == "jenkins-token"
    assert env["GH_TOKEN"]["valueFrom"]["secretKeyRef"]["key"] == "github-rw"
    items = _kube_volumes(composed)[SECRET_FILES_VOLUME_NAME]["secret"]["items"]
    assert [item["key"] for item in items] == ["jenkins-token", "github-rw"]


def test_an_unheld_secret_files_key_refuses_naming_the_key() -> None:
    # V11: the refusal an unheld `secrets` value gets — the same ManifestInvalid, so a 422 on
    # restart and recovery on bring-up — naming the key and not the sibling that resolves.
    with pytest.raises(ManifestInvalid) as exc:
        _compose_manifest({**SAMPLE_MANIFEST, "secretFiles": ["ghost-file-key", "github-rw"]})
    message = str(exc.value)
    assert "ghost-file-key" in message
    assert "github-rw" not in message
    _assert_bare_fact(message)


# --- sandboxAppArmorProfile: the profile a sandboxed session's box is built under (slice 249) --

_SANDBOX_PROFILE = "kubecoder-sandbox"
_SANDBOX_STAMP = {"type": "Localhost", "localhostProfile": _SANDBOX_PROFILE}
_CEXEC_TOOLS = ("esp-idf-tool", "esp-idf")
# Every container class a pod composes: the dev container, an inline tool, a catalog toolchain,
# the two catalog services, samba, the image builder and home-seed.
_SANDBOX_SPREAD_MANIFEST = {**SAMPLE_MANIFEST, "tools": [_TOOL_RENAMED, {"use": "esp-idf"}]}


def _sandbox_config(config_dict=None, *, profile=_SANDBOX_PROFILE) -> dict:
    config = copy.deepcopy(config_dict or SAMPLE_CONFIG)
    config["samba"] = SAMBA_CONFIG_BLOCK
    config["kaniko"] = IMAGE_BUILDER_CONFIG_BLOCK
    if profile is not None:
        config["sandboxAppArmorProfile"] = profile
    return config


def _compose_sandbox_spread(config_dict=None, *, profile=_SANDBOX_PROFILE):
    return _compose_manifest(
        {**_SANDBOX_SPREAD_MANIFEST, "imageBuilder": True},
        config_dict=_sandbox_config(config_dict, profile=profile),
    )


def _app_armor_carriers(composed) -> dict[str, dict]:
    return {
        c["name"]: c["securityContext"]["appArmorProfile"]
        for c in _all_containers(composed)
        if "appArmorProfile" in c.get("securityContext", {})
    }


def _env_json(composed) -> dict:
    return json.loads(composed.config_map(None)["data"]["env.json"])


def test_the_sandbox_profile_is_stamped_on_the_dev_container_and_cexec_targets_only() -> None:
    # V11: the dev container and every daemon-bearing sidecar — the containers a box is built in —
    # carry the Localhost profile; the services, samba, the image builder and the run-to-completion
    # inits run their own workloads and carry none, and the pod level stays the uid triple.
    composed = _compose_sandbox_spread()
    dev_name = composed.pod["spec"]["containers"][0]["name"]
    assert _app_armor_carriers(composed) == dict.fromkeys((dev_name, *_CEXEC_TOOLS), _SANDBOX_STAMP)
    assert set(_activation_map(composed)) == set(_CEXEC_TOOLS)
    others = {c["name"] for c in _all_containers(composed)} - {dev_name, *_CEXEC_TOOLS}
    assert others == {
        "minio",
        "postgres",
        "samba",
        IMAGE_BUILDER_CONTAINER_NAME,
        POLICY_RENDER_NAME,
        HOME_SEED_NAME,
    }
    assert "appArmorProfile" not in composed.pod["spec"]["securityContext"]


def test_the_sandbox_profile_changes_nothing_but_the_stamp() -> None:
    # Unset, the pod composes exactly as it does without the key: strip the stamp off a stamped
    # pod and the two are equal, the inline tool and toolchain gaining no securityContext at all.
    unset = _compose_sandbox_spread(profile=None)
    assert _app_armor_carriers(unset) == {}
    stamped = _compose_sandbox_spread()
    for container in _all_containers(stamped):
        security = container.get("securityContext", {})
        if security.pop("appArmorProfile", None) is not None and not security:
            del container["securityContext"]
    assert stamped.pod == unset.pod


def test_the_worker_is_told_the_profile_its_pod_was_composed_with() -> None:
    # G1: env.json carries the very value stamped on this pod's containers, and None where none is.
    assert _env_json(_compose_sandbox_spread())["sandboxAppArmorProfile"] == _SANDBOX_PROFILE
    assert _env_json(_compose_sandbox_spread(profile=None))["sandboxAppArmorProfile"] is None


def _authored_security_config() -> dict:
    config = copy.deepcopy(SAMPLE_CONFIG)
    config["profiles"]["claude-dev"]["mainContainer"]["securityContext"] = {
        "allowPrivilegeEscalation": False,
        "appArmorProfile": {"type": "Unconfined"},
    }
    config["toolchains"]["esp-idf"]["container"]["securityContext"] = {
        "readOnlyRootFilesystem": True,
        "appArmorProfile": {"type": "RuntimeDefault"},
    }
    return config


def test_the_sandbox_profile_merges_over_an_authored_security_context() -> None:
    # Q3: on the profile's main container and a catalog toolchain's verbatim-copied container the
    # composer's appArmorProfile wins and every other authored key survives — without writing
    # through the shallow copy into the config the next compose reads.
    config = ControllerConfig.model_validate(
        _sandbox_config(_authored_security_config(), profile=_SANDBOX_PROFILE)
    )
    composer = PodComposer(config, "kubecoder-prd", fake_secret_catalog(), SAMPLE_DEPLOYMENT_ID)
    composed = composer.compose(
        ENV_ID,
        "pvginkel/DesignAssistant",
        Manifest.model_validate(_SANDBOX_SPREAD_MANIFEST),
        "control-tok",
        f"{ENV_ID}.self-tok",
        "checksum-key",
        None,
        catalog_names=composer.catalog_names(),
    )
    assert composed.pod["spec"]["containers"][0]["securityContext"] == {
        "allowPrivilegeEscalation": False,
        "appArmorProfile": _SANDBOX_STAMP,
    }
    assert _sidecar(composed, "esp-idf")["securityContext"] == {
        "readOnlyRootFilesystem": True,
        "appArmorProfile": _SANDBOX_STAMP,
    }
    assert config.profiles["claude-dev"].main_container["securityContext"]["appArmorProfile"] == {
        "type": "Unconfined"
    }
    assert config.toolchains["esp-idf"].container["securityContext"]["appArmorProfile"] == {
        "type": "RuntimeDefault"
    }


def test_an_authored_security_context_passes_through_while_the_profile_is_unset() -> None:
    composed = _compose_sandbox_spread(_authored_security_config(), profile=None)
    authored = _authored_security_config()
    assert (
        composed.pod["spec"]["containers"][0]["securityContext"]
        == authored["profiles"]["claude-dev"]["mainContainer"]["securityContext"]
    )
    assert (
        _sidecar(composed, "esp-idf")["securityContext"]
        == authored["toolchains"]["esp-idf"]["container"]["securityContext"]
    )
