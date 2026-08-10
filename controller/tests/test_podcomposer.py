from __future__ import annotations

import copy
import dataclasses
import json
import re
from pathlib import Path
from types import SimpleNamespace

import pytest

from kubecoder_contracts import EnvIssue, IssueSeverity, Manifest, is_platform_env_name
from kubecoder_controller import naming
from kubecoder_controller.config import ControllerConfig
from kubecoder_controller.constants import (
    DEPLOYMENT_ID_ANNOTATION,
    LABEL_ENV_ID,
    LABEL_FRONT_SERVICE,
    LABEL_MANAGED_BY,
    env_labels,
)
from kubecoder_controller.gitclient import repo_slug
from kubecoder_controller.layout import shared_repo_rel_path
from kubecoder_controller.manifest_reader import ManifestInvalid
from kubecoder_controller.podcomposer import (
    CATALOG_UNAVAILABLE_TITLE,
    CONTROL_PORT,
    EXEC_DAEMON_BINARY,
    IMAGE_BUILDER_CONTAINER_NAME,
    IMAGE_BUILDER_SOCKET_ENV_VAR,
    REQUIRED_CATALOG_KEYS,
    RUN_USER_VOLUME,
    SHARED_REPOS_ANNOTATION,
    SHARED_TMP_VOLUME,
    TOOL_ACTIVATION_CONFIG_KEY,
    TOOL_SIDECARS_ANNOTATION,
    VSIX_MOUNT_PATH,
    VSIX_VOLUME_NAME,
    WORKER_BIN_DIR,
    WORKER_IMAGE_BUILDER_BIN_DIR,
    WORKER_MOUNT_ROOT,
    WORKER_VOLUME_NAME,
    CatalogUnavailable,
    PodComposer,
    degrade_catalog_names,
    persistent_overlay_dirs,
    short_tunnel_name,
    validate_home_overlays,
    validate_primary_repo_path,
    validate_shared_repos,
)
from kubecoder_controller.restart_fingerprint import (
    compute_restart_reason,
    fingerprint,
    fingerprint_from_composed,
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
    FakeCoreV1,
    _api_exception,
    fake_secret_catalog,
)

ENV_ID = "pvginkel-designassistant-abc123"
# The env's nested on-disk storage root <slug>/envs/<hash> (D122): env-id "…-abc123" splits to
# slug "pvginkel-designassistant" + hash "abc123", so every per-env hostPath resolves under it.
ENV_REL = "pvginkel-designassistant/envs/abc123"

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
    composer = PodComposer(
        config, "kubecoder-prd", fake_secret_catalog(), SAMPLE_DEPLOYMENT_ID
    )
    return composer.compose(
        ENV_ID,
        "pvginkel/DesignAssistant",
        manifest,
        "control-tok",
        f"{ENV_ID}.self-tok",
        None,
        catalog_names=composer.catalog_names(),
    )


def _compose_manifest(manifest_dict, *, config_dict=None, catalog=None):
    """Compose ``manifest_dict``. ``catalog`` overrides the live admissible-name source — pass a
    ``fake_secret_catalog(...)`` to model a catalog that is missing a key, empty, or unreadable."""
    config = ControllerConfig.model_validate(config_dict or SAMPLE_CONFIG)
    manifest = Manifest.model_validate(manifest_dict)
    composer = PodComposer(
        config,
        "kubecoder-prd",
        catalog if catalog is not None else fake_secret_catalog(),
        SAMPLE_DEPLOYMENT_ID,
    )
    return composer.compose(
        ENV_ID,
        "pvginkel/DesignAssistant",
        manifest,
        "control-tok",
        f"{ENV_ID}.self-tok",
        None,
        catalog_names=composer.catalog_names(),
    )


def test_short_tunnel_name() -> None:
    name = short_tunnel_name(ENV_ID)
    assert name == "kubecoder-abc123"
    assert len(name) <= 20


def test_env_config_map_is_worker_contract() -> None:
    composed = _compose()
    assert composed.config_map["metadata"]["name"] == f"{ENV_ID}-env"
    env = json.loads(composed.config_map["data"]["env.json"])
    assert env["envId"] == ENV_ID
    assert env["cwd"] == "DesignAssistant"
    assert env["github"]["level"] == "rw"
    assert env["codeTunnel"]["autoStart"] is True
    assert env["codeTunnel"]["tunnelName"] == "kubecoder-abc123"
    assert env["controlPort"] == 44555


def test_env_config_map_composes_the_tunnel_without_a_profile_gate() -> None:
    # CT-14 (slice 090): the tunnel block is composed on EVERY env. The removed
    # `if "code-tunnel" in profile.capabilities` gate meant a profile not listing the capability
    # composed no block at all; a profile carrying nothing but `mainContainer` now still yields a
    # fully populated one, defaulting `autoStart` on (D057).
    config_dict = copy.deepcopy(SAMPLE_CONFIG)
    bare = {"mainContainer": config_dict["profiles"]["claude-dev"]["mainContainer"]}
    config_dict["profiles"]["claude-dev"] = bare
    composed = _compose_manifest(SAMPLE_MANIFEST, config_dict=config_dict)
    env = json.loads(composed.config_map["data"]["env.json"])
    assert env["codeTunnel"] == {"autoStart": True, "tunnelName": "kubecoder-abc123"}


def test_env_config_map_tunnel_auto_start_from_profile_default() -> None:
    # The `autoStart` resolution the gate used to wrap is unchanged: with no manifest `codeTunnel`
    # block, the profile's default reaches the worker — including when it is off.
    config_dict = copy.deepcopy(SAMPLE_CONFIG)
    config_dict["profiles"]["claude-dev"]["codeTunnel"] = {"autoStart": False}
    composed = _compose_manifest(SAMPLE_MANIFEST, config_dict=config_dict)
    env = json.loads(composed.config_map["data"]["env.json"])
    assert env["codeTunnel"]["autoStart"] is False
    # Still composed — a profile default of `false` suppresses the auto-start, not the block.
    assert env["codeTunnel"]["tunnelName"] == "kubecoder-abc123"


def test_env_config_map_tunnel_auto_start_manifest_overrides_profile() -> None:
    # The other half of the resolution: a manifest `codeTunnel` block wins over the profile.
    config_dict = copy.deepcopy(SAMPLE_CONFIG)
    config_dict["profiles"]["claude-dev"]["codeTunnel"] = {"autoStart": False}
    composed = _compose_manifest(
        {**SAMPLE_MANIFEST, "codeTunnel": {"autoStart": True}}, config_dict=config_dict
    )
    env = json.loads(composed.config_map["data"]["env.json"])
    assert env["codeTunnel"]["autoStart"] is True


def test_env_config_map_claude_auto_start_from_profile() -> None:
    # A profile that opts claudeCode.autoStart on threads `true` through to the worker env
    # (profile-only; there is no manifest override for it).
    config_dict = copy.deepcopy(SAMPLE_CONFIG)
    config_dict["profiles"]["claude-dev"]["claudeCode"] = {"autoStart": True}
    config = ControllerConfig.model_validate(config_dict)
    manifest = Manifest.model_validate(SAMPLE_MANIFEST)
    composer = PodComposer(
        config, "kubecoder-prd", fake_secret_catalog(), SAMPLE_DEPLOYMENT_ID
    )
    composed = composer.compose(
        ENV_ID,
        "pvginkel/DesignAssistant",
        manifest,
        "tok",
        f"{ENV_ID}.self-tok",
        None,
        catalog_names=composer.catalog_names(),
    )
    env = json.loads(composed.config_map["data"]["env.json"])
    assert env["claudeCode"]["autoStart"] is True


def test_env_config_map_claude_auto_start_default_false() -> None:
    # The stock profile carries no claudeCode block, so suppression (false) must reach the
    # worker — assert it explicitly rather than letting the default ride.
    env = json.loads(_compose().config_map["data"]["env.json"])
    assert env["claudeCode"]["autoStart"] is False


def test_env_config_map_repo_dirs_primary_only() -> None:
    # CT-03: with no extra repos, repoDirs is just the primary repo's dir name (the last segment
    # of owner/Name — the single source the controller actually clones into).
    env = json.loads(_compose().config_map["data"]["env.json"])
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
    env = json.loads(_compose_manifest(manifest_dict).config_map["data"]["env.json"])
    assert env["repoDirs"] == ["DesignAssistant", "libs/other", "thing"]


def test_env_config_map_carries_packages() -> None:
    # A manifest declaring apt packages must carry them through to the worker's env.json,
    # so the worker has the names to install (slice 005 LV-01).
    config = ControllerConfig.model_validate(SAMPLE_CONFIG)
    manifest = Manifest.model_validate({**SAMPLE_MANIFEST, "packages": ["cowsay"]})
    composer = PodComposer(
        config, "kubecoder-prd", fake_secret_catalog(), SAMPLE_DEPLOYMENT_ID
    )
    composed = composer.compose(
        ENV_ID,
        "pvginkel/DesignAssistant",
        manifest,
        "tok",
        f"{ENV_ID}.self-tok",
        None,
        catalog_names=composer.catalog_names(),
    )
    env = json.loads(composed.config_map["data"]["env.json"])
    assert env["packages"] == ["cowsay"]


def test_env_config_map_packages_empty_by_default() -> None:
    # A manifest with no packages yields an empty list (unchanged behaviour).
    env = json.loads(_compose().config_map["data"]["env.json"])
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
    env = json.loads(_compose_manifest(manifest_dict).config_map["data"]["env.json"])
    assert env["preamble"]["instructions"] == "Use the web port for the UI."


def test_env_config_map_preamble_instructions_empty_by_default() -> None:
    # An env with no preamble carries the empty-string default.
    env = json.loads(_compose().config_map["data"]["env.json"])
    assert env["preamble"]["instructions"] == ""


def test_env_config_map_instruction_sections_empty_by_default() -> None:
    # An env whose catalog services/tools carry no instructions anywhere → instructionSections is []
    # and preamble.instructions is "".
    env = json.loads(_compose().config_map["data"]["env.json"])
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
        _compose_manifest(manifest_dict, config_dict=_instr_config()).config_map["data"]["env.json"]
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
        _compose_manifest(manifest_dict, config_dict=config_dict).config_map["data"]["env.json"]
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
    serialized = json.dumps(dataclasses.asdict(composed), default=str)
    assert blurb not in serialized
    # And specifically nowhere in the instructionSections it DOES project (they carry instructions).
    env = json.loads(composed.config_map["data"]["env.json"])
    assert all(blurb not in s["instructions"] for s in env["instructionSections"])


def test_instruction_sections_same_catalog_blurb_across_envs() -> None:
    # CT-09: service/toolchain instructions are shared-catalog sourced, so the SAME service used in
    # two different envs renders the identical blurb (not a per-env override).
    config_dict = copy.deepcopy(SAMPLE_CONFIG)
    config_dict["services"]["postgres"]["instructions"] = "Postgres on :5432."
    config = ControllerConfig.model_validate(config_dict)
    manifest = Manifest.model_validate(SAMPLE_MANIFEST)
    composer = PodComposer(
        config, "kubecoder-prd", fake_secret_catalog(), SAMPLE_DEPLOYMENT_ID
    )

    def _postgres_blurb(env_id: str) -> str:
        env = json.loads(
            composer.compose(
                env_id,
                "pvginkel/DesignAssistant",
                manifest,
                "t",
                f"{env_id}.self-tok",
                None,
                catalog_names=composer.catalog_names(),
            ).config_map["data"]["env.json"]
        )
        return next(
            s["instructions"] for s in env["instructionSections"] if s["name"] == "postgres"
        )

    a = _postgres_blurb("pvginkel-designassistant-aaa111")
    b = _postgres_blurb("pvginkel-designassistant-bbb222")
    assert a == b == "Postgres on :5432."


def test_control_secret_carries_both_tokens() -> None:
    # TS-02-01 (CT-01): the per-env Secret carries BOTH the control token and the self-action token
    # under distinct keys, the values differ, and the self-action token keeps its env-id prefix.
    composed = _compose()
    assert composed.secret["metadata"]["name"] == f"{ENV_ID}-control"
    string_data = composed.secret["stringData"]
    assert set(string_data) == {"controlToken", "selfActionToken"}
    assert string_data["controlToken"] == "control-tok"
    assert string_data["selfActionToken"] == f"{ENV_ID}.self-tok"
    assert string_data["selfActionToken"] != string_data["controlToken"]
    assert string_data["selfActionToken"].startswith(f"{ENV_ID}.")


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
    composer = PodComposer(
        config, "kubecoder-prd", fake_secret_catalog(), SAMPLE_DEPLOYMENT_ID
    )
    svc = composer.compose(
        ENV_ID,
        "pvginkel/DA",
        manifest,
        "tok",
        f"{ENV_ID}.self-tok",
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
                    "subfolder": "edge",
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
    composer = PodComposer(
        config, "kubecoder-prd", fake_secret_catalog(), SAMPLE_DEPLOYMENT_ID
    )
    svc = composer.compose(
        ENV_ID,
        "pvginkel/DA",
        manifest,
        "tok",
        f"{ENV_ID}.self-tok",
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
    terms = spec["affinity"]["nodeAffinity"][
        "requiredDuringSchedulingIgnoredDuringExecution"
    ]["nodeSelectorTerms"][0]["matchExpressions"]
    keys = {t["key"]: t["values"][0] for t in terms}
    assert keys == {"homelab.local/storage": "zpool5", "homelab.local/performance": "high"}
    assert spec["tolerations"][0]["key"] == "homelab.local/performance"
    assert spec["tolerations"][0]["effect"] == "NoSchedule"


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


def test_home_seed_is_three_dotfiles_seed_once_if_absent() -> None:
    # TS-POD-15 (F7, CT-08): the home-seed init collapses to a 3-file seed-once-if-absent dotfile
    # copy. It seeds exactly .bash_logout/.bashrc/.profile, each guarded by '[ ! -f /shared-home/$f
    # ]' (copy-only-if-absent, never clobber a user edit), drops .npmrc, runs no overlay-copy loop,
    # and mounts only home->/shared-home (no _SEED_STAGE mounts). .npm-global is never seeded — it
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
    # the shared home is mounted ASIDE (not over /home/ubuntu) so the image originals show
    assert seed_mounts == {"home": "/shared-home"}
    # no overlay (_SEED_STAGE) seed mounts survive
    assert "home-npm-global" not in seed_mounts
    assert "home-local" not in seed_mounts
    # it must NOT mount the shared home over /home/ubuntu, or the image's home is shadowed
    assert "/home/ubuntu" not in set(seed_mounts.values())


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
    # .cache is a per-env persistent overlay (still mounted at $HOME/<dir>)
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
        else:  # minio / postgres / home-seed
            assert mounts == [], init["name"]
    for container in pod["spec"]["containers"][1:]:
        assert all(m["name"] != "run-kubecoder" for m in container.get("volumeMounts", []))


# --- slice 068 (D137): per-pod writable /etc/claude-code emptyDir + dev-container mount -------


def test_etc_claude_code_volume_is_emptydir() -> None:
    # A volume named 'etc-claude-code' is a per-pod emptyDir (so the worker can render the per-env
    # Claude preamble at /etc/claude-code/CLAUDE.md despite the dev container being non-root and
    # /etc being root-owned); it is unshared per-pod, never a hostPath.
    pod = _compose().pod
    vols = {v["name"]: v for v in pod["spec"]["volumes"]}
    assert vols["etc-claude-code"]["emptyDir"] == {}
    assert "hostPath" not in vols["etc-claude-code"]


def test_etc_claude_code_mounted_on_dev_container_at_fixed_path() -> None:
    # The dev container mounts 'etc-claude-code' at the fixed literal /etc/claude-code — writable
    # (no readOnly), no subPath.
    pod = _compose().pod
    dev = pod["spec"]["containers"][0]
    mount = next(m for m in dev["volumeMounts"] if m["name"] == "etc-claude-code")
    assert mount == {"name": "etc-claude-code", "mountPath": "/etc/claude-code"}
    assert "readOnly" not in mount  # writable
    assert "subPath" not in mount


def test_etc_claude_code_mounted_only_on_dev_container() -> None:
    # /etc/claude-code is the dev container's only — no init/service/tool sidecar mounts it.
    pod = _compose().pod
    dev = pod["spec"]["containers"][0]
    assert any(m["name"] == "etc-claude-code" for m in dev["volumeMounts"])
    for container in pod["spec"].get("initContainers", []):
        assert all(m["name"] != "etc-claude-code" for m in container.get("volumeMounts", []))
    for container in pod["spec"]["containers"][1:]:
        assert all(m["name"] != "etc-claude-code" for m in container.get("volumeMounts", []))


def test_kubecoder_status_file_env_var_removed() -> None:
    # TS-07-03 (CT-07): KUBECODER_STATUS_FILE is gone — no state-dir env var is delivered (the
    # worker hard-codes /var/lib/kubecoder-worker; the halves stay decoupled).
    pod = _compose().pod
    dev = pod["spec"]["containers"][0]
    env = {e["name"]: e for e in dev["env"]}
    assert "KUBECODER_STATUS_FILE" not in env
    # No env var carries the state mount path either.
    assert not any(
        e.get("value") == "/var/lib/kubecoder-worker" for e in dev["env"]
    )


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


def _compose_with_name(name):
    config = ControllerConfig.model_validate(SAMPLE_CONFIG)
    manifest = Manifest.model_validate(SAMPLE_MANIFEST)
    composer = PodComposer(
        config, "kubecoder-prd", fake_secret_catalog(), SAMPLE_DEPLOYMENT_ID
    )
    return composer.compose(
        ENV_ID,
        "pvginkel/DesignAssistant",
        manifest,
        "tok",
        f"{ENV_ID}.self-tok",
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
        vols["home-local"]["image"]["reference"]
        == "registry:5000/kube-coder-dev-local-home:latest"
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
    # TS-01-01/TS-01-02 (CT-01): the worker volume is an ImageVolume carrying an explicit
    # ``pullPolicy: Always`` (card 304 — the dev/prd tag split broke the implicit-Always premise
    # slice 011 relied on; folded into D145's slice-100 interim), no subPath, mirroring the
    # local-home ImageVolume shape; its dev mount lands it read-only at /opt/kubecoder/bin (slice
    # 104 — the image root IS the bin directory) with no subPath. The deliberate divergence from
    # the local-home mount: the worker mount carries readOnly: True, the local-home mount none.
    composed = _compose()
    vols = {v["name"]: v for v in composed.pod["spec"]["volumes"]}
    dev = composed.pod["spec"]["containers"][0]

    worker_vol = vols["worker"]
    assert worker_vol["image"] == {
        "reference": "registry:5000/kubecoder-worker:latest",
        "pullPolicy": "Always",
    }
    assert "subPath" not in worker_vol
    # same {reference, pullPolicy} shape as the local-home ImageVolume (only the reference differs)
    local_vol = vols["home-local"]
    assert set(worker_vol) == set(local_vol)  # both {name, image}
    assert set(worker_vol["image"]) == set(local_vol["image"])  # both {reference, pullPolicy}
    assert local_vol["image"]["pullPolicy"] == "Always"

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
    # images.vsix, the same explicit pullPolicy: Always the other two ImageVolumes carry, no
    # subPath (silently ignored on this cluster) — mounted read-only at /opt/kubecoder/share, the
    # sibling ../share/extension.vsix the worker resolves off its own executable. Both ends pinned
    # as literals: the mount path is the bin mount's sibling, not the constants agreeing with
    # themselves. It reaches the dev container and NO other container, and no flag gates it — the
    # negative is asserted across the full sidecar spread (services, an inline tool, a toolchain,
    # samba and the home-seed init).
    composed = _compose_manifest(
        {**SAMPLE_MANIFEST, "tools": [_TOOL_RENAMED, {"use": "esp-idf"}]},
        config_dict={**copy.deepcopy(SAMPLE_CONFIG), "samba": SAMBA_CONFIG_BLOCK},
    )
    vols = {v["name"]: v for v in composed.pod["spec"]["volumes"]}
    assert vols[VSIX_VOLUME_NAME] == {
        "name": "vsix",
        "image": {"reference": "registry:5000/kubecoder-vsix:latest", "pullPolicy": "Always"},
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

    assert set(re.findall(r"ln -s worker (\S+)", text)) == {"cexec", "cexecd", "kanikod", "kc"}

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
    ".cache",
    ".vscode-cli-servers",
    ".vscode-server",
    ".vscode-remote-containers",
    ".vscode-cli-data",  # re-tiered to per-env persistent (D088) — the tunnel identity now survives
)


def test_persistent_overlays_default_system_list() -> None:
    # TS-01-01: a manifest with no home_overlays → each system-list dir is a hostPath volume at
    # <zfsHost>/<env-id>/home/<dir> (DirectoryOrCreate) mounted at $HOME/<dir>; none is an emptyDir.
    composed = _compose()
    vols = _vols(composed)
    mounts = _dev_mounts(composed)
    for dirname in _SYSTEM_OVERLAYS:
        vol = f"home-{dirname.lstrip('.')}"
        assert vols[vol]["hostPath"]["path"] == f"/zpool-dev/{ENV_REL}/home/{dirname}"
        assert vols[vol]["hostPath"]["type"] == "DirectoryOrCreate"
        assert "emptyDir" not in vols[vol]
        assert mounts[vol] == f"/home/ubuntu/{dirname}"
    # the reclaimed npm dirs (slice 116) must not creep back into the default set
    assert "home-npm" not in vols
    assert "home-npm-global" not in vols


def test_persistent_overlays_union_manifest() -> None:
    # TS-01-02: homeOverlays [.gradle, .nuget] → the persistent set is the system list followed
    # by .gradle, .nuget (system-first then manifest declaration order); each a hostPath under
    # <env-id>/home/<dir> mounted at $HOME/<dir>.
    composed = _compose_manifest({**SAMPLE_MANIFEST, "homeOverlays": [".gradle", ".nuget"]})
    vols = _vols(composed)
    mounts = _dev_mounts(composed)
    for dirname in (".gradle", ".nuget"):
        vol = f"home-{dirname.lstrip('.')}"
        assert vols[vol]["hostPath"]["path"] == f"/zpool-dev/{ENV_REL}/home/{dirname}"
        assert mounts[vol] == f"/home/ubuntu/{dirname}"
    # order is system-first then manifest declaration order
    persistent = [
        v["name"]
        for v in composed.pod["spec"]["volumes"]
        if v["name"].startswith("home-") and "hostPath" in v
    ]
    assert persistent == [
        "home-cache",
        "home-vscode-cli-servers",
        "home-vscode-server",
        "home-vscode-remote-containers",
        "home-vscode-cli-data",
        "home-gradle",
        "home-nuget",
    ]


def test_persistent_overlay_dirs_helper_dedups_and_orders() -> None:
    # The single-source-of-truth helper: system list first, then manifest
    # entries not already present, deduplicated across the system list AND repeats within the
    # manifest, order-preserved. (Signature widened to (manifest, config) — slice 054.)
    config = ControllerConfig.model_validate(SAMPLE_CONFIG)
    manifest = Manifest.model_validate(
        {**SAMPLE_MANIFEST, "homeOverlays": [".cache", ".gradle", ".gradle", ".nuget"]}
    )
    assert persistent_overlay_dirs(manifest, config) == [
        ".cache",
        ".vscode-cli-servers",
        ".vscode-server",
        ".vscode-remote-containers",
        ".vscode-cli-data",
        ".gradle",
        ".nuget",
    ]


def test_persistent_overlays_dedup_system_entry() -> None:
    # TS-01-03: homeOverlays [.cache] duplicates a system entry → exactly ONE .cache volume and
    # ONE .cache mount (no duplicate volume name, which would be an invalid pod).
    composed = _compose_manifest({**SAMPLE_MANIFEST, "homeOverlays": [".cache"]})
    cache_vols = [v for v in composed.pod["spec"]["volumes"] if v["name"] == "home-cache"]
    assert len(cache_vols) == 1
    dev = composed.pod["spec"]["containers"][0]
    cache_mounts = [m for m in dev["volumeMounts"] if m["name"] == "home-cache"]
    assert len(cache_mounts) == 1


def test_kube_dir_is_a_per_pod_emptydir() -> None:
    # slice 127 (#397): ~/.kube is the per-pod emptyDir overlay `home-kube` — NOT a hostPath and
    # NOT the shared home — so nothing an earlier pod or an earlier grant left there is visible,
    # and the dir is writable by the env uid under the pod's fsGroup (kubectl's discovery cache).
    # The rest of the overlay tiers are unchanged: .cache stays per-env persistent, .local the
    # ImageVolume.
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
        "cache",  # home-cache collides with the system-list .cache volume
        "local",  # home-local collides with the .local ImageVolume
        "..cache",  # lstrips to home-cache — same collision via different dotting
    ],
)
def test_reject_home_overlay_alternate_dotting_collision_pure(entry: str) -> None:
    # M1 (GUARD-Q1): a contract-valid entry whose DERIVED volume name collides with a built-in
    # tier — even though the AUTHORED string differs from the built-in's authored dir — is rejected
    # by the pure validator (it would otherwise emit a pod with duplicate volume names).
    config = ControllerConfig.model_validate(SAMPLE_CONFIG)
    manifest = Manifest.model_validate({**SAMPLE_MANIFEST, "homeOverlays": [entry]})
    with pytest.raises(ManifestInvalid) as exc:
        validate_home_overlays(manifest, config)
    msg = str(exc.value)
    assert entry in msg
    assert f"home-{entry.lstrip('.')}" in msg  # the derived volume name is named


@pytest.mark.parametrize("entry", ["cache", "local", "..cache"])
def test_reject_home_overlay_alternate_dotting_collision_compose(entry: str) -> None:
    # M1: the same bypass cases are rejected on the compose/create path (sync 422 / create error),
    # not just via the pure validator.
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
    # M1 (CT-01): a VERBATIM system-list entry (.cache) is a legitimate dedup — it does NOT trip
    # the built-in-collision guard, and composes to exactly one .cache volume/mount.
    composed = _compose_manifest({**SAMPLE_MANIFEST, "homeOverlays": [".cache"]})
    cache_vols = [v for v in composed.pod["spec"]["volumes"] if v["name"] == "home-cache"]
    assert len(cache_vols) == 1
    dev = composed.pod["spec"]["containers"][0]
    assert len([m for m in dev["volumeMounts"] if m["name"] == "home-cache"]) == 1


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
        None,
        catalog_names=composer.catalog_names(),
    )
    assert composed.service is None


def test_github_none_omits_gh_token() -> None:
    config = ControllerConfig.model_validate(SAMPLE_CONFIG)
    manifest = Manifest.model_validate({**SAMPLE_MANIFEST, "capabilities": {"github": "none"}})
    composer = PodComposer(
        config, "kubecoder-prd", fake_secret_catalog(), SAMPLE_DEPLOYMENT_ID
    )
    pod = composer.compose(
        ENV_ID,
        "pvginkel/DA",
        manifest,
        "tok",
        f"{ENV_ID}.self-tok",
        None,
        catalog_names=composer.catalog_names(),
    ).pod
    env_names = {e["name"] for e in pod["spec"]["containers"][0]["env"]}
    assert "GH_TOKEN" not in env_names


# --- tool sidecars (D078) + tool-container parity (slice 055, D117) ---------------------


# The dev-container-exclusive base mounts a tool sidecar never carries. run-kubecoder left this
# set in slice 119: tool-parity sidecars now mount it (read-only), so it is no longer dev-only.
# The worker ImageVolume left it in slice 125: every tool sidecar mounts it, because the exec
# daemon it runs as its container command comes from there. The vsix ImageVolume JOINED it in
# slice 104: only the dev container runs the VS Code tunnel that installs the extension.
_DEV_ONLY_MOUNTS = {"env-config", "state", "etc-claude-code", VSIX_VOLUME_NAME}
# The base mounts excluded from the byte-equality home-stack parity subset (_home_stack): the
# dev-only set, the worker ImageVolume (a binary delivery, not part of the home stack — asserted
# on its own), and run-kubecoder, which BOTH roles mount but with different specs — writable
# {name, mountPath} on dev, read-only {name, mountPath, readOnly} on the sidecar — so it can
# never join a byte-identical comparison. Doubles as the isolation set the samba sidecar asserts
# disjoint from.
_NON_PARITY_BASE_MOUNTS = _DEV_ONLY_MOUNTS | {"run-kubecoder", WORKER_VOLUME_NAME}
_SHARED_RUNTIME_MOUNTS = {SHARED_TMP_VOLUME, RUN_USER_VOLUME}


def _sidecar(composed, name: str) -> dict:
    return {c["name"]: c for c in composed.pod["spec"]["initContainers"]}[name]


def _mounts_map(container) -> dict[str, str]:
    return {m["name"]: m["mountPath"] for m in container["volumeMounts"]}


def _home_stack(container) -> dict[str, dict]:
    """The shared home-stack + kubeconfig portion of a container's mounts (name -> the full mount
    spec minus its name) — i.e. everything except work, the non-parity base mounts (the dev-only
    set plus run-kubecoder, whose dev/sidecar specs deliberately differ), the shared-runtime
    mounts, and any /dev/shm mount. This is the D117 parity subset that must be byte-identical
    between the dev container and every tool sidecar."""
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
    # .vscode-cli-data, the base kubeconfig) + the shared /tmp + /run/user/<uid> — and carries no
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
    composed = _compose_manifest(
        {**SAMPLE_MANIFEST, "tools": [_TOOL_RENAMED, {"use": "esp-idf"}]}
    )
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
    composed = _compose_manifest(
        {**SAMPLE_MANIFEST, "tools": [_TOOL_RENAMED, {"use": "esp-idf"}]}
    )
    for name in ("esp-idf-tool", "esp-idf"):
        mount = next(
            m for m in _sidecar(composed, name)["volumeMounts"] if m["name"] == "run-kubecoder"
        )
        assert mount == {
            "name": "run-kubecoder",
            "mountPath": "/run/kubecoder",
            "readOnly": True,
        }


def test_tool_sidecar_excludes_dev_only_mounts() -> None:
    # TS-01 (invert of the old no-overlays assertion): the tool DOES mount the home overlays +
    # .local now (and, since slice 119, run-kubecoder read-only; since slice 125, the worker
    # ImageVolume), and only the genuinely dev-container-exclusive mounts (env-config, state,
    # /etc/claude-code, and — since slice 104 — the vsix ImageVolume) remain absent from the
    # sidecar.
    pod = _compose_manifest({**SAMPLE_MANIFEST, "tools": [_TOOL]}).pod
    sidecar = {c["name"]: c for c in pod["spec"]["initContainers"]}["esp-idf"]
    mount_names = {m["name"] for m in sidecar["volumeMounts"]}
    # the overlays + .local ARE present now
    assert {"home", "home-local", "home-cache", "home-vscode-cli-data"} <= mount_names
    assert "run-kubecoder" in mount_names  # read-only since slice 119, asserted in its own test
    assert WORKER_VOLUME_NAME in mount_names  # the exec daemon's own volume, slice 125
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


def test_toolchain_and_inline_converge_on_parity_stack() -> None:
    # TS-POD-17 (CT-03/RE-01): the inline-tool sidecar and the toolchain sidecar converge on the
    # SAME mount set (the shared parity helper) — work + the home stack + shared /tmp + /run/user.
    composed = _compose_manifest(
        {**SAMPLE_MANIFEST, "tools": [_TOOL_RENAMED, {"use": "esp-idf"}]}
    )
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
    composed = _compose_manifest(
        {**SAMPLE_MANIFEST, "tools": [_TOOL_RENAMED, {"use": "esp-idf"}]}
    )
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
    composed = _compose_manifest(
        {**SAMPLE_MANIFEST, "tools": [_TOOL_RENAMED, {"use": "esp-idf"}]}
    )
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
            "valueFrom": {
                "secretKeyRef": {"name": f"{ENV_ID}-control", "key": "selfActionToken"}
            },
        }
    ]
    assert {
        "name": "SECRET",
        "valueFrom": {"secretKeyRef": {"name": "s", "key": "k"}},
    } in sidecar["env"]


def test_tool_sidecar_excludes_dev_only_kubecoder_vars() -> None:
    # CT-06: KUBECODER_ENV_JSON / KUBECODER_TOOL_ACTIVATION_JSON / KUBECODER_ENVIRONMENT_NAME are
    # NOT projected onto a tool sidecar — composed WITH a display name, the one case that would
    # leak ENVIRONMENT_NAME — while the dev container keeps all three.
    composed = _compose_with_name_and_manifest(
        {**SAMPLE_MANIFEST, "tools": [_TOOL_RENAMED, {"use": "esp-idf"}]}, name="My Env"
    )
    excluded = {
        "KUBECODER_ENV_JSON",
        "KUBECODER_TOOL_ACTIVATION_JSON",
        "KUBECODER_ENVIRONMENT_NAME",
    }
    assert excluded <= set(_dev_env_names(composed))
    for name in ("esp-idf-tool", "esp-idf"):
        env_names = {e["name"] for e in _sidecar(composed, name)["env"]}
        assert env_names.isdisjoint(excluded), name


def test_service_sidecar_gets_no_platform_env() -> None:
    # CT-07 (operator-confirmed, slice 088): a service sidecar is NOT routed through the tool-env
    # seam — its pod spec carries no controller-projected KUBECODER_* at all. Load-bearing
    # exclusion, not an incidental omission: the platform block is tools-only. Narrowed by slice
    # 135 to exactly one exception — a service's DECLARED catalog secrets — which is asserted
    # below; everything else the tool sidecars get still stays out.
    composed = _compose_manifest({**SAMPLE_MANIFEST, "tools": [_TOOL]})
    for svc in ("minio", "postgres"):
        sidecar = _sidecar(composed, svc)
        env_names = {e["name"] for e in sidecar.get("env", [])}
        assert not any(n.startswith("KUBECODER_") for n in env_names), svc
        # A service declaring no secrets gets no injected env at all and no envFrom — the composer
        # copies the catalog's container verbatim.
        assert "envFrom" not in sidecar, svc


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
    # The narrowed CT-07 contract: declared secrets are the ONLY thing that crosses. The sidecar
    # still carries no KUBECODER_* block, no envFrom, no home stack and no shared /tmp — its mounts
    # are exactly the catalog's plus the dataPath one.
    composed = _compose_secret_service()

    sidecar = _sidecar(composed, "gitproxy")
    assert [e["name"] for e in sidecar["env"]] == ["GIT_USERNAME", "GITHUB_TOKEN"]
    assert "envFrom" not in sidecar
    assert _mounts_map(sidecar) == {"svc-gitproxy": "/var/lib/gitproxy"}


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
    composed = _compose_manifest(
        {**SAMPLE_MANIFEST, "tools": [_TOOL_RENAMED, {"use": "esp-idf"}]}
    )
    dev = composed.pod["spec"]["containers"][0]
    for container in (dev, _sidecar(composed, "esp-idf-tool"), _sidecar(composed, "esp-idf")):
        mounts = _mounts_map(container)
        assert mounts[SHARED_TMP_VOLUME] == "/tmp"
        assert mounts[RUN_USER_VOLUME] == "/run/user/1000"


def test_shared_runtime_not_on_service_or_init_containers() -> None:
    # TS-03-03: the service sidecars (minio/postgres) and the home-seed init do NOT mount /tmp or
    # /run/user — the share is scoped to the dev container + tool sidecars only.
    pod = _compose_manifest({**SAMPLE_MANIFEST, "tools": [_TOOL]}).pod
    for init in pod["spec"]["initContainers"]:
        if init["name"] == "esp-idf":
            continue  # the tool sidecar DOES get them (asserted elsewhere)
        names = {m["name"] for m in init.get("volumeMounts", [])}
        assert names.isdisjoint(_SHARED_RUNTIME_MOUNTS), init["name"]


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
    return json.loads(composed.config_map["data"][TOOL_ACTIVATION_CONFIG_KEY])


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
    assert _compose().config_map["data"][TOOL_ACTIVATION_CONFIG_KEY] == "{}"
    # ...and so does a manifest whose every entry is a selector dropped for naming no catalog
    # toolchain (slice 099): the map is keyed by the container names cexec targets, and a dropped
    # toolchain has none. "Only when no tools are DECLARED" stopped being the condition here.
    dropped = _compose_manifest({**SAMPLE_MANIFEST, "tools": [{"use": "ghost"}]})
    assert dropped.config_map["data"][TOOL_ACTIVATION_CONFIG_KEY] == "{}"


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
    env_json = json.loads(composed.config_map["data"]["env.json"])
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
    composed = _compose_manifest(
        {**SAMPLE_MANIFEST, "tools": [_TOOL_RENAMED, {"use": "esp-idf"}]}
    )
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
    composed = _compose_manifest(
        {**SAMPLE_MANIFEST, "tools": [_TOOL_RENAMED, {"use": "esp-idf"}]}
    )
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
    # home-seed init gains the parity stack (no home overlays, no HOME, no /tmp or /run/user, no
    # .local, no /dev/shm); the worker ImageVolume + home-seed stay byte-unchanged.
    composed = _compose_manifest(
        {**SAMPLE_MANIFEST, "tools": [_TOOL_RENAMED, {"use": "esp-idf"}]}
    )
    tool_names = {"esp-idf", "esp-idf-tool"}
    for init in composed.pod["spec"]["initContainers"]:
        if init["name"] in tool_names:
            continue
        names = {m["name"] for m in init.get("volumeMounts", [])}
        # no parity mounts leaked into a service / home-seed container. (home-seed legitimately
        # mounts the `home` base volume aside at /shared-home — pre-055, not a parity mount — so the
        # `home` base itself is not asserted absent; the parity home OVERLAYS and shared-runtime
        # mounts are.)
        assert not any(n.startswith("home-") for n in names), init["name"]
        assert names.isdisjoint({SHARED_TMP_VOLUME, RUN_USER_VOLUME}), init["name"]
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
    assert init_names == {"minio", "postgres", "home-seed"}  # no tool sidecars


def test_dev_mounts_are_append_only_shared_runtime_at_end() -> None:
    # TS-01-01 (CT-01): the dev container's mount list carries the two shared-runtime mounts
    # appended at the END. Assert the home-stack order verbatim (slice 105 re-tiered
    # .vscode-cli-data to the tail of the persistent overlays; slice 116 reclaimed .npm and
    # .npm-global out of the system list), then the runtime mounts.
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
        ("home-cache", "/home/ubuntu/.cache"),
        ("home-vscode-cli-servers", "/home/ubuntu/.vscode-cli-servers"),
        ("home-vscode-server", "/home/ubuntu/.vscode-server"),
        ("home-vscode-remote-containers", "/home/ubuntu/.vscode-remote-containers"),
        ("home-vscode-cli-data", "/home/ubuntu/.vscode-cli-data"),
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
    # ordering: the toolchain overlay lands AFTER the system list + any manifest overlays
    persistent = [
        v["name"]
        for v in composed.pod["spec"]["volumes"]
        if v["name"].startswith("home-") and "hostPath" in v
    ]
    assert persistent[-1] == "home-espressif"
    assert persistent.count("home-espressif") == 1


def test_toolchain_overlay_dedups_with_manifest_and_system() -> None:
    # TS-POD-03: an EXACT-dirname repeat across sources (a toolchain overlay also named by the
    # manifest, and a manifest overlay duplicating a system dir) dedups to exactly one volume each.
    config_dict = copy.deepcopy(SAMPLE_CONFIG)
    config_dict["toolchains"]["esp-idf"]["homeOverlays"] = [".cache", ".gradle"]
    composed = _compose_manifest(
        {**SAMPLE_MANIFEST, "tools": [{"use": "esp-idf"}], "homeOverlays": [".gradle"]},
        config_dict=config_dict,
    )
    vols = [v["name"] for v in composed.pod["spec"]["volumes"]]
    assert vols.count("home-cache") == 1  # toolchain .cache dedups the system-list .cache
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


def test_unknown_toolchain_use_composes_as_if_it_had_never_been_selected() -> None:
    # TS-POD-07 (CT-14), inverted by slice 099 (qa_log A9). THE ORACLE TEST for the drop, and the
    # standard build-toolchains.md already sets for an unselected toolchain: "a deployment/manifest
    # that does not select it is byte-for-byte unaffected". A dropped one must reduce to exactly
    # that — so the assertion is the whole ComposedEnv, not a list of artifacts someone has to keep
    # complete. A toolchain contributes artifacts across seven call sites; any per-artifact test is
    # a checklist that silently stops covering the next one added.
    #
    # The surviving selector is loaded with every knob a toolchain has — instructions, an
    # activation wrapper, a /dev/shm size, home overlays and an exposed port — so it contributes at
    # every one of the seven sites and the comparison has the most to catch. The ghost is
    # declared BETWEEN two surviving entries, which is what makes this an ordering assertion too —
    # a drop that left a gap, or shifted the init containers, would not compare equal.
    config_dict = copy.deepcopy(SAMPLE_CONFIG)
    esp = config_dict["toolchains"]["esp-idf"]
    esp["instructions"] = "idf.py is on PATH"
    esp["activationWrapper"] = ["/opt/esp/export.sh"]
    esp["shmSize"] = "512Mi"
    esp["skipParityChecks"] = True
    rich = {"use": "esp-idf", "expose": [8080]}
    clean = _compose_manifest(
        {**SAMPLE_MANIFEST, "tools": [rich, _TOOL_RENAMED]}, config_dict=config_dict
    )
    degraded = _compose_manifest(
        {**SAMPLE_MANIFEST, "tools": [rich, {"use": "ghost"}, _TOOL_RENAMED]},
        config_dict=config_dict,
    )

    assert dataclasses.replace(degraded, issues=clean.issues) == clean
    (issue,) = _warnings(degraded)
    assert "ghost" in _issue_text(issue)


def test_dropped_toolchain_leaves_nothing_at_any_of_the_seven_sites() -> None:
    # The oracle above proves the composition is unaffected; this one localises a failure to a site,
    # which the oracle cannot. Every artifact class a toolchain contributes is asserted absent for
    # the dropped selector and PRESENT for the surviving one, so a half-drop cannot pass by
    # emitting nothing at all.
    #
    # Four of these sites index the resolved {use: ToolchainConfig} map from a loop over the tools
    # entries — instruction sections, Service ports, the sidecar emission, and the parity/activation
    # fold. If the drop reached the map but not the loop, each is a raw KeyError, which sync_service
    # does not map: an unhandled 500 rather than problem+json. Asserting only one of the four would
    # pass on a partial lockstep fix.
    config_dict = copy.deepcopy(SAMPLE_CONFIG)
    config_dict["toolchains"]["esp-idf"]["instructions"] = "idf.py is on PATH"
    composed = _compose_manifest(
        {
            **SAMPLE_MANIFEST,
            "tools": [{"use": "esp-idf", "expose": [8080]}, {"use": "ghost", "expose": [9999]}],
        },
        config_dict=config_dict,
    )

    env_json = json.loads(composed.config_map["data"]["env.json"])
    assert [s["name"] for s in env_json["instructionSections"]] == ["esp-idf"]  # site 3
    port_names = {p["name"] for p in (composed.service or {}).get("spec", {}).get("ports", [])}
    assert "esp-idf-8080" in port_names and "ghost-9999" not in port_names  # site 4
    init_names = {c["name"] for c in composed.pod["spec"]["initContainers"]}
    assert "esp-idf" in init_names and "ghost" not in init_names  # site 5
    volume_names = {v["name"] for v in composed.pod["spec"]["volumes"]}
    assert "home-espressif" in volume_names  # sites 1 + 6: the survivor's overlay
    assert not any("ghost" in name for name in volume_names)
    assert set(_activation_map(composed)) == {"esp-idf"}  # site 7
    annotation = composed.pod["metadata"]["annotations"][TOOL_SIDECARS_ANNOTATION]
    assert set(annotation.split(",")) == {"esp-idf"}  # the annotation walk

    (issue,) = _warnings(composed)
    assert "ghost" in _issue_text(issue)


@pytest.mark.parametrize("inline_tools", [0, 1, 2])
def test_one_entry_per_dropped_selector_whatever_the_sidecar_count(inline_tools: int) -> None:
    # CT-30, the multiplicity guard, and the reason this degrade could not simply reuse the shape of
    # the other three. They are each decided ONCE inside compose(); the toolchain's chokepoint is
    # reached ten or more times per composition, and the count RISES with the manifest's sidecar
    # count (persistent_overlay_dirs re-enters it once per tool sidecar via the parity mounts). A
    # warning filed at the chokepoint would therefore be filed ten or more times, a number no fixed
    # assertion can pin — which is why the requirement is count-INDEPENDENT and this test is
    # parametrized over sidecar count rather than written against one fixture.
    tools = [{"use": "ghost"}] + [
        {**_TOOL, "name": f"inline-{i}"} for i in range(inline_tools)
    ]
    composed = _compose_manifest({**SAMPLE_MANIFEST, "tools": tools})

    assert len(_warnings(composed)) == 1


def test_a_manifest_of_only_dropped_selectors_composes_like_no_tools_block() -> None:
    # The edge where the annotation walk and its EMIT GATE have to agree. The gate used to read the
    # raw manifest.tools, so a manifest whose only entry is a dropped selector would emit a
    # tool-sidecars annotation carrying one dangling name — a pod claiming a sidecar it does not
    # have, against D6's self-identification contract. Both halves now read the composed list.
    composed = _compose_manifest({**SAMPLE_MANIFEST, "tools": [{"use": "ghost"}]})
    baseline = _compose()  # SAMPLE_MANIFEST declares no tools at all

    assert TOOL_SIDECARS_ANNOTATION not in composed.pod["metadata"]["annotations"]
    assert _activation_map(composed) == {}
    assert dataclasses.replace(composed, issues=baseline.issues) == baseline


def test_dropped_toolchain_named_like_a_reserved_container_does_not_fail_the_env() -> None:
    # The policy fork A9 resolves: "dropped" means it disappears, so a dropped toolchain contributes
    # no reserved-name candidate either. The reserved-name CHECK walks every effective tool name, so
    # a selector named like a controller-emitted container would otherwise still fail an environment
    # it is no longer part of — the toolchain would be both absent and fatal at once.
    #
    # 'home-seed' is NOT in this catalog, so the selector is dropped rather than resolved; the
    # sibling test_toolchain_reserved_name_collision_rejected adds it to the catalog and still
    # rejects, which is what keeps the guard itself pinned.
    composed = _compose_manifest({**SAMPLE_MANIFEST, "tools": [{"use": "home-seed"}]})

    init_names = [c["name"] for c in composed.pod["spec"]["initContainers"]]
    assert init_names.count("home-seed") == 1  # the controller's own init, and only it
    assert len(_warnings(composed)) == 1


def test_dropping_the_only_port_source_yields_a_port_less_env() -> None:
    # The knock-on: _service returns None when no ports remain, so an env whose only exposed port
    # came from a dropped toolchain legitimately composes with NO Service. Correct, not a fault —
    # pinned because `composed.service is None` reads like a bug to a later reader.
    composed = _compose_manifest(
        {
            **SAMPLE_MANIFEST,
            "tools": [{"use": "ghost", "expose": [9999]}],
            "ports": [],
            "services": [],
        }
    )

    assert composed.service is None
    assert len(_warnings(composed)) == 1


@pytest.mark.parametrize(
    ("manifest_extra", "toolchain_extra"),
    [
        # the port-name collision (test_toolchain_exposed_port_collision_rejected's premise)
        ({"ports": [{"name": "esp-idf-8080", "port": 5000, "type": "http"}]}, {}),
        # the manifest-vs-toolchain derived overlay-name collision
        ({"homeOverlays": ["gradle"]}, {"homeOverlays": [".gradle"]}),
        # the DNS-1123-unsafe toolchain overlay
        ({}, {"homeOverlays": [".Foo"]}),
    ],
)
def test_a_dropped_toolchain_no_longer_reaches_the_rejections_it_used_to(
    manifest_extra: dict, toolchain_extra: dict
) -> None:
    # Three rejections are DELIBERATELY LOST by A9, recorded here so a reviewer can tell a ruled
    # consequence from a regression. Each case is the exact manifest+catalog pair that still refuses
    # while the toolchain resolves (the three sibling tests above assert that) — with the catalog
    # entry removed, and nothing else changed. A toolchain the pod never receives contributes no
    # overlay name to collide, no unsafe name to reject, and no port to collide, so all three
    # refusals lose their subject rather than being suppressed.
    config_dict = copy.deepcopy(SAMPLE_CONFIG)
    config_dict["toolchains"]["esp-idf"].update(toolchain_extra)
    manifest_dict = {**SAMPLE_MANIFEST, "tools": [{"use": "esp-idf", "expose": [8080]}]}
    manifest_dict.update(manifest_extra)
    with pytest.raises(ManifestInvalid):
        _compose_manifest(manifest_dict, config_dict=config_dict)  # ...while it resolves

    del config_dict["toolchains"]["esp-idf"]
    composed = _compose_manifest(manifest_dict, config_dict=config_dict)

    assert len(_warnings(composed)) == 1


def test_toolchain_reserved_name_collision_rejected() -> None:
    # TS-POD-08 (CT-04): a selector whose effective name (use) equals a reserved controller-emitted
    # container name is rejected via _reject_reserved_tool_names (walking effective names). Add a
    # 'home-seed' toolchain to the catalog so the selector resolves but the name collides.
    config_dict = copy.deepcopy(SAMPLE_CONFIG)
    config_dict["toolchains"]["home-seed"] = {
        "container": {
            "image": "registry:5000/x:latest",
            "command": ["sleep", "infinity"],
            "resources": {"limits": {"memory": "1Gi"}},
        }
    }
    with pytest.raises(ManifestInvalid) as exc:
        _compose_manifest(
            {**SAMPLE_MANIFEST, "tools": [{"use": "home-seed"}]}, config_dict=config_dict
        )
    assert "home-seed" in str(exc.value)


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


def test_toolchain_annotation_uses_effective_name() -> None:
    # TS-POD-11 (CT-04): the composed pod's TOOL_SIDECARS_ANNOTATION lists the toolchain's effective
    # name (use) alongside any inline tool names, so the restart fingerprint classifies it.
    composed = _compose_manifest(
        {**SAMPLE_MANIFEST, "tools": [{"use": "esp-idf"}, _TOOL_RENAMED]}
    )
    annotations = composed.pod["metadata"]["annotations"]
    assert set(annotations[TOOL_SIDECARS_ANNOTATION].split(",")) == {"esp-idf", "esp-idf-tool"}


def test_no_toolchains_composes_unchanged_persistent_set() -> None:
    # TS-POD-06 (RE-01): a manifest with NO toolchains and NO overlays → the persistent set is
    # exactly the system list — .cache + the four VS Code dirs; .npm/.npm-global are absent
    # (reclaimed by slice 116) — no toolchain sidecars, no annotation.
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
    assert TOOL_SIDECARS_ANNOTATION not in (composed.pod["metadata"].get("annotations") or {})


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


@pytest.mark.parametrize("reserved", ["dev", "home-seed"])
def test_tool_name_collision_rejected(reserved: str) -> None:
    # CT-05/TS-04-01: a tool named after a controller-emitted container (the dev container name
    # 'dev' or the home-seed init) is rejected as a manifest validation error from compose().
    # 'worker-app' is no longer reserved (the worker-staging init is gone — D121).
    tool = {**_TOOL, "name": reserved}
    with pytest.raises(ManifestInvalid):
        _compose_manifest({**SAMPLE_MANIFEST, "tools": [tool]})


def test_worker_app_tool_name_now_accepted() -> None:
    # CT-05/TS-04-02: a tool literally named 'worker-app' composes cleanly now that the
    # worker-staging init is retired (D121) — it collides with no emitted container — and yields a
    # sidecar named 'worker-app'.
    composed = _compose_manifest(
        {**SAMPLE_MANIFEST, "tools": [{**_TOOL, "name": "worker-app"}]}
    )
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
    composed = _compose_manifest(
        {**SAMPLE_MANIFEST, "tools": [_TOOL]}, config_dict=config_dict
    )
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
    # beyond the service sidecars / home-seed (the worker-staging init is gone — D121).
    pod = _compose().pod  # SAMPLE_MANIFEST declares no tools
    init_names = {c["name"] for c in pod["spec"]["initContainers"]}
    assert init_names == {"minio", "postgres", "home-seed"}


# --- slice 012: kubeconfig file-projection + two-level grant resolution (D085) ----------


def _compose_with_grants(
    *,
    global_dev: bool = False,
    global_prd: bool = False,
    manifest_dev: bool | None = None,
    manifest_prd: bool | None = None,
):
    """Compose an env with the given global kubeAccess defaults + manifest tri-state caps."""
    config = ControllerConfig.model_validate(
        {**SAMPLE_CONFIG, "kubeAccess": {"devWrite": global_dev, "prdWrite": global_prd}}
    )
    caps: dict[str, object] = {"github": "rw"}
    if manifest_dev is not None:
        caps["kubeDevWrite"] = manifest_dev
    if manifest_prd is not None:
        caps["kubePrdWrite"] = manifest_prd
    manifest = Manifest.model_validate({**SAMPLE_MANIFEST, "capabilities": caps})
    composer = PodComposer(
        config, "kubecoder-prd", fake_secret_catalog(), SAMPLE_DEPLOYMENT_ID
    )
    return composer.compose(
        ENV_ID,
        "pvginkel/DA",
        manifest,
        "tok",
        f"{ENV_ID}.self-tok",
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
    return json.loads(composed.config_map["data"]["env.json"])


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
        env = _env_json(composed)
        msg = f"global={global_dev} manifest={manifest_dev}"
        assert ("kubeconfig-dev-write" in vols) is expected, msg
        assert ("kubeconfig-dev-write" in mounts) is expected, msg
        assert "kubeconfig" in vols, msg  # base always projected
        assert env["kubeDevWrite"] is expected, msg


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
        env = _env_json(composed)
        msg = f"global={global_prd} manifest={manifest_prd}"
        assert ("kubeconfig-prd-write" in vols) is expected, msg
        assert ("kubeconfig-prd-write" in mounts) is expected, msg
        assert "kubeconfig" in vols, msg
        assert env["kubePrdWrite"] is expected, msg


def test_kube_overlay_precedes_the_kubeconfig_projections() -> None:
    # slice 127 (#397), the correctness crux: the kubelet mounts in declaration order, so the fresh
    # `home-kube` emptyDir has to be mounted BEFORE the per-file kubeconfig subPath mounts that land
    # inside it. Mounted after, each projection would land on the fleet-shared home and leave the
    # root-owned zero-byte stub the defect is made of.
    composed = _compose_with_grants(manifest_dev=True, manifest_prd=True)
    order = [m["name"] for m in composed.pod["spec"]["containers"][0]["volumeMounts"]]
    for projection in ("kubeconfig", "kubeconfig-dev-write", "kubeconfig-prd-write"):
        assert order.index("home-kube") < order.index(projection), projection


def test_present_flags_match_projection_independently() -> None:
    # TS-01-06: dev and prd resolve independently; present-flags match exactly which write
    # files were projected when the two grants differ.
    composed = _compose_with_grants(manifest_dev=True, manifest_prd=False)
    vols = _kube_volumes(composed)
    env = _env_json(composed)
    assert "kubeconfig-dev-write" in vols and env["kubeDevWrite"] is True
    assert "kubeconfig-prd-write" not in vols and env["kubePrdWrite"] is False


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
    assert (
        front["metadata"]["annotations"]["nginx.webathome.org/server-name"]
        == naming.offload_host(ENV_ID, "web")
    )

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


# --- slice 069: the Samba /work sidecar (D139, CT-01/CT-02/RE-01) -----------------------


def _compose_samba(manifest_dict=None):
    """Compose against SAMPLE_CONFIG augmented with the samba block (D139). SAMPLE_CONFIG itself
    stays samba-less (conftest §1a decision); samba tests opt in through this helper. Defaults to
    SAMPLE_MANIFEST; pass a manifest dict for the port-less / collision cases."""
    config = ControllerConfig.model_validate({**SAMPLE_CONFIG, "samba": SAMBA_CONFIG_BLOCK})
    manifest = Manifest.model_validate(
        manifest_dict if manifest_dict is not None else SAMPLE_MANIFEST
    )
    composer = PodComposer(
        config, "kubecoder-prd", fake_secret_catalog(), SAMPLE_DEPLOYMENT_ID
    )
    return composer.compose(
        ENV_ID,
        "pvginkel/DesignAssistant",
        manifest,
        "control-tok",
        f"{ENV_ID}.self-tok",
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
    slug = repo_slug(_SHARED["url"])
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
    assert sidecar["envFrom"] == [
        {"secretRef": {"name": SAMBA_CONFIG_BLOCK["credentialSecret"]}}
    ]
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


def test_samba_appended_before_home_seed() -> None:
    # TS-02-07 (CT-01): samba is appended AFTER the service/tool sidecars and immediately BEFORE
    # home-seed, which stays the last init container. SAMPLE_MANIFEST selects minio + postgres.
    init_names = [c["name"] for c in _compose_samba().pod["spec"]["initContainers"]]
    assert init_names[-1] == "home-seed"
    assert init_names[-2] == "samba"
    assert set(init_names) == {"minio", "postgres", "samba", "home-seed"}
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
    assert init_names == {"minio", "postgres", "home-seed"}
    port_names = {p["name"] for p in composed.service["spec"]["ports"]}
    assert "samba" not in port_names
    vol_names = {v["name"] for v in composed.pod["spec"]["volumes"]}
    assert "samba-config" not in vol_names


def test_samba_env_fingerprint_stable() -> None:
    # RE-01: a samba env reports no restart delta against itself, so it does not sit in a permanent
    # restart-required loop. A controller-emitted sidecar carries no tool annotation, so samba lands
    # in the `services` member (unported: its Service entry is named plainly, not `{name}-{port}`) —
    # asserted DIRECTLY, because `fingerprint_from_composed` delegates straight back to
    # `fingerprint(composed.pod, composed.service)` and the two sides here are therefore one
    # derivation run twice. The comparison alone passes just as well with samba dropped from the
    # member outright; only the membership assertion can fail on that.
    composed = _compose_samba()
    running = fingerprint(
        composed.pod,
        composed.service,
        catalog_secret_name=CATALOG_SECRET_NAME,
        dev_container_name="dev",
    )
    assert dict(running.services)["samba"] == ()
    candidate = fingerprint_from_composed(composed, catalog_secret_name=CATALOG_SECRET_NAME)
    assert compute_restart_reason(running, candidate) is None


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
    # carrying the chart's image and declaring imagePullPolicy Always (there is no raw container
    # dict for the chart to write it into). Its command is kanikod out of the worker ImageVolume,
    # the socket it binds, then the chart's executor flags VERBATIM and in order — the literals
    # HelmCharts and the worker both have to agree on.
    sidecar = _sidecar(_compose_builder(), IMAGE_BUILDER_CONTAINER_NAME)
    assert sidecar["image"] == IMAGE_BUILDER_CONFIG_BLOCK["image"]
    assert sidecar["restartPolicy"] == "Always"
    assert sidecar["securityContext"] == {"runAsUser": 0}
    assert sidecar["imagePullPolicy"] == "Always"
    assert sidecar["command"] == [
        "/kubecoderenvtools/bin/kanikod",
        "/kubecoderenvtools/var/exec.sock",
        *IMAGE_BUILDER_CONFIG_BLOCK["executorFlags"],
    ]


def test_image_builder_is_not_a_tool_and_not_reachable_by_cexec() -> None:
    # R1/V01/V50: the builder is controller-composed infrastructure in the samba style — in neither
    # catalog. It carries no tool-sidecars annotation entry and no tool-activation entry, and
    # ``cexec`` refuses a target with no socket on that channel, so `cexec kaniko` names no
    # reachable container. The interface card #433 reported against ceased to exist.
    composed = _compose_builder()
    assert IMAGE_BUILDER_CONTAINER_NAME not in _activation_map(composed)
    assert TOOL_SIDECARS_ANNOTATION not in composed.pod["metadata"]["annotations"]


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
    assert set(mounts).isdisjoint(_DEV_ONLY_MOUNTS)  # no env-config/state/etc-claude-code/vsix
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
        "imagePullPolicy",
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


def test_image_builder_appended_before_home_seed() -> None:
    # home-seed stays the last init container; the builder lands after the service/tool sidecars.
    init_names = [c["name"] for c in _compose_builder().pod["spec"]["initContainers"]]
    assert init_names[-1] == "home-seed"
    assert init_names[-2] == IMAGE_BUILDER_CONTAINER_NAME
    assert set(init_names) == {"minio", "postgres", IMAGE_BUILDER_CONTAINER_NAME, "home-seed"}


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
    assert json.loads(composed.config_map["data"]["env.json"]).get("imageBuilder") is not True, why


def test_image_builder_worker_flag_follows_the_composed_builder() -> None:
    # R25's plumbing: the worker gates its rendered CLAUDE.md guidance off this flag, so it must be
    # true exactly where a builder container exists — never off the manifest key alone (the
    # negative half of that is the parametrized test above).
    env = json.loads(_compose_builder().config_map["data"]["env.json"])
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


def _builder_fingerprint(composed):
    return fingerprint(
        composed.pod,
        composed.service,
        catalog_secret_name=CATALOG_SECRET_NAME,
        dev_container_name="dev",
    )


def test_image_builder_env_fingerprint_stable_and_lands_in_services() -> None:
    # R32: the builder is a controller-emitted, unannotated sidecar, so its PRESENCE lands in the
    # `services` member (name + ports only; it has no ports) — asserted directly, since the two
    # sides of a self-comparison are one derivation run twice. No permanent restart loop.
    composed = _compose_builder()
    running = _builder_fingerprint(composed)
    assert dict(running.services)[IMAGE_BUILDER_CONTAINER_NAME] == ()
    candidate = fingerprint_from_composed(composed, catalog_secret_name=CATALOG_SECRET_NAME)
    assert compute_restart_reason(running, candidate) is None


def test_image_builder_chart_supplied_content_fingerprints() -> None:
    # R32, settled as "add a member": `services` compares name and ports only, so without a member
    # of its own a chart-side change to the builder would reach only environments that happened to
    # restart for another reason — and R12's whole premise is that a flag change is chart-side.
    # ALL THREE of the block's chart-supplied keys are read once at container start (the memory
    # limit as much as the flags: raising it because builds OOM-kill must reach running envs), so
    # each reports a restart, in the closed vocabulary.
    running = _builder_fingerprint(_compose_builder())
    bumped = copy.deepcopy(_builder_config_dict())
    bumped["kaniko"]["image"] = "registry:5000/kaniko:next"
    reflagged = copy.deepcopy(_builder_config_dict())
    reflagged["kaniko"]["executorFlags"] = ["--cleanup"]
    resized = copy.deepcopy(_builder_config_dict())
    resized["kaniko"]["resources"] = {"limits": {"memory": "8Gi"}}
    for config_dict in (bumped, reflagged, resized):
        candidate = fingerprint_from_composed(
            _compose_manifest(_BUILDER_MANIFEST, config_dict=config_dict),
            catalog_secret_name=CATALOG_SECRET_NAME,
        )
        assert compute_restart_reason(running, candidate) == "the image builder changed"


def test_toggling_the_opt_in_restarts() -> None:
    # The other half of R32: the manifest key is a membership change in `services` AND populates the
    # new member, so an environment that opts in (or out) restarts.
    running = _builder_fingerprint(
        _compose_manifest(SAMPLE_MANIFEST, config_dict=_builder_config_dict())
    )
    candidate = fingerprint_from_composed(
        _compose_builder(), catalog_secret_name=CATALOG_SECRET_NAME
    )
    assert compute_restart_reason(running, candidate) is not None
    assert running.image_builder is None


def test_a_tool_named_kaniko_does_not_populate_the_image_builder_member() -> None:
    # The classification guard: 'kaniko' is only a reserved container name where the builder is
    # composed, so an env that did not opt in may carry a TOOL of that name. Reading its image into
    # the member would report an image-builder delta for an environment that has no builder.
    composed = _compose_manifest(
        {**SAMPLE_MANIFEST, "tools": [{**_TOOL, "name": "kaniko"}]},
        config_dict=_builder_config_dict(),
    )
    assert _builder_fingerprint(composed).image_builder is None


# --- slice 058: shared-repo overmount + annotation + admission guard (TS-05, D122) -------

_SHARED = {"url": "https://github.com/netide/Thing.git", "path": "libs/thing", "shared": True}


def test_shared_repo_hostpath_and_overmount() -> None:
    # TS-05-01/02 (CT-05/CT-02, m4): a shared extra composes a 'sharedrepo-<slug>' hostPath volume
    # at <slug>/repos/<repo-slug> (a sibling of envs/, NOT under this env's folder) and a
    # dev-container overmount at /work/<path>; the composed hostPath equals the node form of
    # storage's shared_repo_dir for the same url (single-source slug, m4).
    composed = _compose_manifest({**SAMPLE_MANIFEST, "repos": [_SHARED]})
    vols = {v["name"]: v for v in composed.pod["spec"]["volumes"]}
    slug = repo_slug(_SHARED["url"])  # netide-thing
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
    slug = repo_slug(_SHARED["url"])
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
    volume = f"sharedrepo-{repo_slug(_SHARED['url'])}"
    assert volume in {v["name"] for v in composed.pod["spec"]["volumes"]}
    mounts = _sidecar(composed, "samba")["volumeMounts"]
    assert [m for m in mounts if m["name"] == volume] == [
        {"name": volume, "mountPath": "/work/libs/thing"}
    ]
    names = [m["name"] for m in mounts]
    assert names.index("work") < names.index(volume)


def test_shared_repo_annotation_sorted() -> None:
    # TS-05-03: the pod carries SHARED_REPOS_ANNOTATION = sorted '<path>=<repo-slug>' pairs.
    second = {"url": "https://github.com/pvginkel/Alpha.git", "path": "a", "shared": True}
    pod = _compose_manifest({**SAMPLE_MANIFEST, "repos": [_SHARED, second]}).pod
    assert pod["metadata"]["annotations"][SHARED_REPOS_ANNOTATION] == (
        "a=pvginkel-alpha,libs/thing=netide-thing"  # sorted by the "<path>=<slug>" string
    )


def test_no_shared_repos_no_volume_mount_or_annotation() -> None:
    # TS-05-05 (RE-01): an ordinary (non-shared) extra composes no sharedrepo-* volume/mount and no
    # annotation; it still lands under work/ via the normal path (no overmount).
    ordinary = {"url": "https://github.com/netide/Thing.git", "path": "libs/thing"}
    composed = _compose_manifest({**SAMPLE_MANIFEST, "repos": [ordinary]})
    assert not any(v["name"].startswith("sharedrepo-") for v in composed.pod["spec"]["volumes"])
    assert not any(n.startswith("sharedrepo-") for n in _dev_mounts(composed))
    assert SHARED_REPOS_ANNOTATION not in (composed.pod["metadata"].get("annotations") or {})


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
    # slice 130: the same refusal at the compose seam the SYNC path drives (there via a 422). It
    # fires before any builder, so the collision never reaches repo_dirs or the shared-repo mounts.
    with pytest.raises(ManifestInvalid, match="primary repo's checkout directory"):
        _compose_manifest({**SAMPLE_MANIFEST, "repos": [{**_SHARED, "path": "DesignAssistant"}]})


def test_shared_repo_and_tool_annotations_coexist() -> None:
    # TS-05-06 (M2): a manifest with BOTH a tool sidecar AND a shared repo carries BOTH annotation
    # keys in one merged dict — neither clobbers the other (each independently omitted when empty).
    pod = _compose_manifest({**SAMPLE_MANIFEST, "tools": [_TOOL], "repos": [_SHARED]}).pod
    ann = pod["metadata"]["annotations"]
    assert ann[TOOL_SIDECARS_ANNOTATION] == "esp-idf"
    assert ann[SHARED_REPOS_ANNOTATION] == "libs/thing=netide-thing"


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
    # TS-09-01 (CT-04): an env with NO tools and NO shared repos — the case that used to compose a
    # pod with no ``annotations`` key at all — carries the composing controller's deployment id,
    # verbatim (embedded space and all), as the ONLY pod annotation.
    composed = _compose()  # SAMPLE_MANIFEST declares no tools and no shared repos
    assert composed.pod["metadata"]["annotations"] == {
        DEPLOYMENT_ID_ANNOTATION: SAMPLE_DEPLOYMENT_ID
    }


def test_deployment_stamp_coexists_with_both_conditional_annotations() -> None:
    # TS-09-02 (CT-04, the M2 regression): an env with a tool sidecar AND a shared repo carries all
    # THREE controller-internal keys in the ONE merged dict — the unconditional stamp neither
    # clobbers nor is clobbered by the two conditional ones (a lost tools key would silently
    # misclassify the tool as a catalog sidecar).
    composed = _compose_manifest({**SAMPLE_MANIFEST, "tools": [_TOOL], "repos": [_SHARED]})
    annotations = composed.pod["metadata"]["annotations"]
    assert annotations == {
        DEPLOYMENT_ID_ANNOTATION: SAMPLE_DEPLOYMENT_ID,
        TOOL_SIDECARS_ANNOTATION: "esp-idf",
        SHARED_REPOS_ANNOTATION: "libs/thing=netide-thing",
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
        composed.config_map,
        composed.secret,
        composed.service,
        *composed.front_services,
    ]
    assert composed.front_services  # the offloaded port really composed a front Service
    for obj in others:
        assert DEPLOYMENT_ID_ANNOTATION not in (obj["metadata"].get("annotations") or {})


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
    # THE regression that protects every RUNNING env: the dev container's restart-fingerprint
    # resources member compares every NON-memory key in both ``limits`` and ``requests``, so a
    # composer-injected cpu request would churn a false `restart_required` delta on every env at the
    # first sync after the deploy. A cpu limit with no cpu request must therefore stay request-less.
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
    composer = PodComposer(
        config, "kubecoder-prd", fake_secret_catalog(), SAMPLE_DEPLOYMENT_ID
    )
    first = composer.compose(
        ENV_ID,
        "pvginkel/DesignAssistant",
        manifest,
        "control-tok",
        f"{ENV_ID}.self-tok",
        None,
        catalog_names=composer.catalog_names(),
    )
    second = composer.compose(
        ENV_ID,
        "pvginkel/DesignAssistant",
        manifest,
        "control-tok",
        f"{ENV_ID}.self-tok",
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


# --- the catalog-backed manifest names DEGRADE (slice 099: profile / services / secrets) -------
#     Every one of these asserted a REJECTION until slice 099. The environment now starts, the
#     unknown name is dropped or substituted, and what was decided is carried out of compose on
#     ComposedEnv.issues as a `warning`. A bare "it composed" assertion is not enough for any of
#     them: the point is that the operator is TOLD what went missing.


def _warnings(composed) -> list[EnvIssue]:
    """The degrade entries composition recorded, asserted to be warnings — never errors. `error`
    means the environment could not start (D165), and none of these stops it starting."""
    assert all(issue.severity is IssueSeverity.warning for issue in composed.issues)
    return composed.issues


def _issue_text(issue: EnvIssue) -> str:
    return f"{issue.title} {issue.detail or ''}"


def test_unknown_profile_composes_on_the_default_with_a_warning() -> None:
    # TS-CAT-01, inverted by slice 099 (qa_log A3/Q8): a manifest naming a profile absent from
    # config.profiles no longer refuses — it composes on the CONFIGURED DEFAULT and says so. The
    # substitution is the whole point, so assert the composed container is the default profile's,
    # not merely that compose() returned.
    composed = _compose_manifest({**SAMPLE_MANIFEST, "profile": "ghost"})

    assert composed.pod["spec"]["containers"][0]["name"] == "dev"  # the default profile's container
    (issue,) = _warnings(composed)
    text = _issue_text(issue)
    assert "ghost" in text  # what was asked for
    assert "claude-dev" in text  # ...and what was composed instead
    assert issue.time is not None  # a recorded decision, not a per-read re-derivation


@pytest.mark.parametrize("entry", ["ghost", {"use": "ghost", "expose": [9000]}])
def test_unknown_service_is_dropped_from_every_composition_site(entry) -> None:
    # TS-CAT-02, inverted. A services entry naming a service absent from config.services — in
    # EITHER authoring form — is DROPPED, and the drop must reach every site that dereferences the
    # catalog, not just the sidecar. A half-drop is the failure mode: the ConfigMap and Service
    # builders read config.services[...] as kwargs that evaluate BEFORE _pod's, so a filter applied
    # any later is still a raw KeyError (an unhandled 500 on the sync seam).
    # postgres is given an `instructions` blurb so site 1 has something POSITIVE to assert: the
    # known service contributes a section and the dropped one contributes none. Without it the
    # sample catalog produces no sections at all and the assertion would pass vacuously.
    config_dict = copy.deepcopy(SAMPLE_CONFIG)
    config_dict["services"]["postgres"]["instructions"] = "psql is on :5432"
    composed = _compose_manifest(
        {**SAMPLE_MANIFEST, "services": [entry, "postgres"]}, config_dict=config_dict
    )

    env_json = json.loads(composed.config_map["data"]["env.json"])
    assert [s["name"] for s in env_json["instructionSections"]] == ["postgres"]  # site 1
    port_names = {p["name"] for p in (composed.service or {}).get("spec", {}).get("ports", [])}
    assert not any(name.startswith("ghost") for name in port_names)  # site 2
    init_names = {c["name"] for c in composed.pod["spec"]["initContainers"]}
    assert "ghost" not in init_names  # sites 3 + 5 (the init list head IS the service sidecar)
    assert "postgres" in init_names  # ...and the known service survived
    volume_names = {v["name"] for v in composed.pod["spec"]["volumes"]}
    assert "svc-ghost" not in volume_names  # site 4
    assert "svc-postgres" in volume_names

    (issue,) = _warnings(composed)
    assert "ghost" in _issue_text(issue)


def test_service_named_against_empty_catalog_is_dropped_with_a_warning() -> None:
    # TS-CAT-03, inverted: `services` defaults to {} in the config — naming any service against an
    # EMPTY catalog drops it and warns, rather than refusing or crashing.
    config_dict = copy.deepcopy(SAMPLE_CONFIG)
    config_dict["services"] = {}
    composed = _compose_manifest(
        {**SAMPLE_MANIFEST, "services": ["postgres"]}, config_dict=config_dict
    )

    init_names = {c["name"] for c in composed.pod["spec"]["initContainers"]}
    assert "postgres" not in init_names
    (issue,) = _warnings(composed)
    assert "postgres" in _issue_text(issue)


def test_service_whose_declared_secret_is_missing_is_dropped_whole() -> None:
    # Slice 135, and the ruling behind it: a service is dropped ENTIRELY when the live catalog lacks
    # a key its catalog entry declares — not merely stripped of the env var, which would leave a
    # sidecar that starts and then fails every request. So assert the same sites the unknown-name
    # drop asserts (sidecar, data volume, exposed port), and that the environment still composes.
    # An unseeded key, which is the expected landing state for a chart entry whose catalog property
    # OpenBao does not carry yet. (Dropping a key from the fake catalog cannot model it: every other
    # SAMPLE_CATALOG_KEYS member is a REQUIRED_CATALOG_KEYS entry, whose absence is fatal.)
    composed = _compose_secret_service(
        secrets={"SOPS_AGE_KEY": "unseeded-catalog-key"},
        services=[{"use": "gitproxy", "expose": [6061]}, "postgres"],
    )

    init_names = {c["name"] for c in composed.pod["spec"]["initContainers"]}
    assert "gitproxy" not in init_names
    assert "postgres" in init_names  # the sibling service is untouched
    assert "svc-gitproxy" not in {v["name"] for v in composed.pod["spec"]["volumes"]}
    port_names = {p["name"] for p in (composed.service or {}).get("spec", {}).get("ports", [])}
    assert not any(name.startswith("gitproxy") for name in port_names)

    (issue,) = _warnings(composed)
    text = _issue_text(issue)
    assert "gitproxy" in text  # the service that went missing
    assert "unseeded-catalog-key" in text  # ...and the catalog key it wanted
    # The manifest is blameless here — the fault is the catalog's — so the remedy points at ESO and
    # the catalog Secret, not at .kubecoder/config.yaml.
    assert "ESO" in text and CATALOG_SECRET_NAME in text
    assert ".kubecoder/config.yaml" not in text


def test_dropping_the_only_exposed_service_yields_a_port_less_env() -> None:
    # The edge the drop creates: _service returns None when no ports remain, so an env whose only
    # exposed service is unknown legitimately composes with NO Service at all. Correct, not a fault
    # — and worth pinning, because "composed.service is None" looks like a bug to a later reader.
    composed = _compose_manifest(
        {**SAMPLE_MANIFEST, "services": [{"use": "ghost", "expose": [9000]}], "ports": []}
    )

    assert composed.service is None
    assert len(_warnings(composed)) == 1


def test_unknown_secret_value_omits_the_env_var_and_asks_about_eso() -> None:
    # TS-CAT-04, inverted, and the case the whole slice started from (card #252). It is the secrets
    # VALUES (the catalog keys) that are checked, not the env var names. An unknown value means the
    # env var is simply NOT INJECTED — so the blind secretKeyRef that would wedge the pod in
    # CreateContainerConfigError/Pending is never emitted, exactly as the old refusal ensured — and
    # the environment starts anyway. The other secrets are unaffected.
    composed = _compose_manifest(
        {
            **SAMPLE_MANIFEST,
            "secrets": {"OPENAI_API_KEY": "openai-api-key", "GHOST": "ghost-key"},
        }
    )

    dev_env = {e["name"]: e for e in composed.pod["spec"]["containers"][0]["env"]}
    assert "GHOST" not in dev_env
    assert dev_env["OPENAI_API_KEY"]["valueFrom"]["secretKeyRef"] == {
        "name": CATALOG_SECRET_NAME,
        "key": "openai-api-key",
    }

    (issue,) = _warnings(composed)
    text = _issue_text(issue)
    assert "GHOST" in text  # the env var that went missing
    assert "ghost-key" in text  # ...and the catalog key it wanted
    # CT-21 / qa_log A1: the operator's expected cause is a key just added to OpenBao and to a
    # manifest but not yet materialised, so the wording must send them to look at ESO.
    assert "ESO" in text
    assert CATALOG_SECRET_NAME in text


def test_each_unknown_name_files_its_own_entry() -> None:
    # TS-CAT-05, inverted. The old guard aggregated all three into ONE "; "-joined message because
    # it had one exception to raise. A list has no such constraint, and one entry per problem is
    # what lets the operator fix them independently.
    composed = _compose_manifest(
        {
            **SAMPLE_MANIFEST,
            "profile": "ghost-profile",
            "services": ["ghost-service"],
            "secrets": {"OPENAI_API_KEY": "ghost-key"},
        }
    )

    issues = _warnings(composed)
    assert len(issues) == 3
    texts = [_issue_text(issue) for issue in issues]
    assert sum("ghost-profile" in t for t in texts) == 1
    assert sum("ghost-service" in t for t in texts) == 1
    assert sum("ghost-key" in t for t in texts) == 1


def test_a_degraded_name_does_not_mask_a_fatal_manifest_fault() -> None:
    # Re-pointed by task 03a. It was written against the unknown toolchain `use` as its fatal half,
    # which A9 has now made a degrade too — so the fatal is taken from a guard that still refuses:
    # a homeOverlays entry deriving an invalid DNS-1123 volume name.
    #
    # The claim is unchanged and is the one worth keeping: degrading one kind does not swallow a
    # fault on another. The profile is substituted, composition proceeds all the way into _pod, and
    # the unrealizable overlay raises there — and the fault the operator is told about is the one
    # that actually stopped the environment, not the one that was quietly worked around.
    with pytest.raises(ManifestInvalid) as exc:
        _compose_manifest(
            {**SAMPLE_MANIFEST, "profile": "ghost-profile", "homeOverlays": [".Foo"]}
        )
    assert "home-Foo" in str(exc.value)
    assert "ghost-profile" not in str(exc.value)


def test_all_four_catalog_backed_names_file_their_own_entry() -> None:
    # The cross-path case, and what proves the two code paths file onto ONE list consistently. The
    # toolchain runs on its own path — decided in _catalog_tools, ten-plus times per composition —
    # while the other three are decided once inside degrade_catalog_names' manifest rewrite. A
    # manifest that mistypes all four still yields exactly four independently fixable entries, and
    # the environment composes.
    composed = _compose_manifest(
        {
            **SAMPLE_MANIFEST,
            "profile": "ghost-profile",
            "services": ["ghost-service"],
            "secrets": {"OPENAI_API_KEY": "ghost-key"},
            "tools": [{"use": "ghost-toolchain"}],
        }
    )

    texts = [_issue_text(issue) for issue in _warnings(composed)]
    assert len(texts) == 4
    for needle in ("ghost-profile", "ghost-service", "ghost-key", "ghost-toolchain"):
        assert sum(needle in t for t in texts) == 1


def test_manifest_without_profile_composes_on_the_default() -> None:
    # TS-CAT-06: `profile` is OPTIONAL — an absent one resolves to config.default_profile (whose
    # own catalog membership is checked at config load). NOT a degrade: this is the fleet-wide
    # regression slice 099 could introduce, since most environments never name a profile at all.
    manifest_dict = {k: v for k, v in SAMPLE_MANIFEST.items() if k != "profile"}
    composed = _compose_manifest(manifest_dict)
    assert composed.pod["spec"]["containers"][0]["name"] == "dev"  # the default profile's container
    assert composed.issues == []  # asking for the default is not a mistake to warn about


def test_empty_profile_composes_on_the_default() -> None:
    # TS-CAT-06: an EMPTY profile is falsy, and ControllerConfig.profile resolves `name or
    # default_profile` — so it means the default, exactly as an absent key does. The degrade check
    # gates on the same falsiness, which is why `profile: ""` is a fallback and not a substitution.
    composed = _compose_manifest({**SAMPLE_MANIFEST, "profile": ""})
    assert composed.pod["spec"]["containers"][0]["name"] == "dev"  # the default profile's container
    assert composed.issues == []


def test_empty_services_and_secrets_compose() -> None:
    # TS-CAT-06: empty `services` / `secrets` blocks are valid — no service sidecar, no catalog env
    # ref, nothing dropped and so nothing to warn about.
    composed = _compose_manifest({**SAMPLE_MANIFEST, "services": [], "secrets": {}})
    init_names = {c["name"] for c in composed.pod["spec"]["initContainers"]}
    assert "postgres" not in init_names and "minio" not in init_names
    dev_env = {e["name"] for e in composed.pod["spec"]["containers"][0]["env"]}
    assert "OPENAI_API_KEY" not in dev_env
    assert composed.issues == []


def test_degrade_catalog_names_is_pure() -> None:
    # TS-CAT-07: the degrade is a pure function of (manifest, config, catalog_names) — callable
    # directly, repeatable, and it does NOT mutate the manifest it was handed. That last part is
    # what lets compose() rebind its parameter safely, and it is what keeps the caller's on-disk
    # manifest (which store.py and sync_service also read) describing what the operator wrote
    # rather than what composition settled for. The admissible names arrive as a PARAMETER: that is
    # what keeps this pure at all, since resolving them is a cluster read.
    config = ControllerConfig.model_validate(SAMPLE_CONFIG)
    names = frozenset(SAMPLE_CATALOG_KEYS)
    clean = Manifest.model_validate(SAMPLE_MANIFEST)
    bad = Manifest.model_validate(
        {**SAMPLE_MANIFEST, "profile": "ghost", "services": ["ghost-service"]}
    )

    assert degrade_catalog_names(
        clean, config, names, catalog_secret_name=CATALOG_SECRET_NAME
    ).issues == []
    # the clean manifest is passed straight through — no needless copy
    assert (
        degrade_catalog_names(
            clean, config, names, catalog_secret_name=CATALOG_SECRET_NAME
        ).manifest
        is clean
    )

    first = degrade_catalog_names(bad, config, names, catalog_secret_name=CATALOG_SECRET_NAME)
    second = degrade_catalog_names(bad, config, names, catalog_secret_name=CATALOG_SECRET_NAME)
    assert len(first.issues) == len(second.issues) == 2
    assert first.manifest.profile is None and first.manifest.services == []
    assert bad.profile == "ghost"  # the input is untouched
    assert bad.services == ["ghost-service"]


# --- slice 099 / R1: the admissible names come from the LIVE catalog Secret -------------------
#     Two failure branches that must never collapse into one:
#       (a) the catalog could not be read AT ALL      -> CatalogUnavailable, the seam refuses
#       (b) the catalog read fine, a manifest name is absent -> ManifestInvalid, exactly as before
#     Collapsing (a) into an empty admissible set would turn one ESO hiccup into a fleet-wide
#     admission outage — every running env's next sync rejecting every `secrets:` entry.
#     ``_compose_manifest`` resolves the names the way the bring-up and sync seams do (one
#     ``catalog_names()`` per attempt, handed to compose), so (a) surfaces out of the helper.


def test_compose_never_resolves_the_catalog_itself() -> None:
    # The mechanism behind the seams' single resolution (test_environment_service pins what it
    # buys): compose does no cluster I/O at all — it decides on the set it was handed, which is the
    # same set the create path already provisioned the service data directories from. Driven with a
    # catalog whose every read raises: composition succeeds, so it made none.
    config = ControllerConfig.model_validate(SAMPLE_CONFIG)
    composer = PodComposer(
        config, "kubecoder-prd", fake_secret_catalog(None), SAMPLE_DEPLOYMENT_ID
    )

    composed = composer.compose(
        ENV_ID,
        "pvginkel/DesignAssistant",
        Manifest.model_validate(SAMPLE_MANIFEST),
        "control-tok",
        f"{ENV_ID}.self-tok",
        None,
        catalog_names=frozenset(SAMPLE_CATALOG_KEYS),
    )

    # ...and the handed set is what admits names: the manifest's `openai-api-key` is projected.
    dev_env = {e["name"] for e in composed.pod["spec"]["containers"][0]["env"]}
    assert "OPENAI_API_KEY" in dev_env
    assert composed.issues == []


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
    # name would have been in the old config list. (Slice 099 task 03 turned the refusal this
    # asserted into the degrade below; the source-of-truth claim is unchanged.)
    composed = _compose_manifest(
        {**SAMPLE_MANIFEST, "secrets": {"OPENAI_API_KEY": "openai-api-key"}},
        catalog=fake_secret_catalog(REQUIRED_CATALOG_KEYS),  # required keys only, no extras
    )

    dev_env = {e["name"] for e in composed.pod["spec"]["containers"][0]["env"]}
    assert "OPENAI_API_KEY" not in dev_env
    (issue,) = _warnings(composed)
    assert "openai-api-key" in _issue_text(issue)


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
    # escape as a raw ApiException, which on the sync path is an unhandled 500.
    class _Exploding(FakeCoreV1):
        def read_namespaced_secret(self, name, _ns, **_kw):
            raise _api_exception(403)

    with pytest.raises(CatalogUnavailable) as exc:
        _compose_manifest(SAMPLE_MANIFEST, catalog=fake_secret_catalog(core=_Exploding()))
    assert CATALOG_SECRET_NAME in str(exc.value)
    assert "could not be read" in str(exc.value)


def test_readable_catalog_missing_a_manifest_name_degrades_rather_than_failing() -> None:
    # CT-07's split, asserted from the OTHER side, and now inverted by task 03 exactly as task 02
    # said it would be. The split itself is what still matters: an UNREADABLE catalog fails the
    # composition (the two tests above), while a readable catalog missing a name the operator asked
    # for merely degrades. Collapsing the two would turn one ESO hiccup into a fleet-wide outage.
    composed = _compose_manifest({**SAMPLE_MANIFEST, "secrets": {"NOPE": "never-declared"}})

    assert composed.pod is not None  # composition SUCCEEDED — there is a pod to apply
    (issue,) = _warnings(composed)
    assert "never-declared" in _issue_text(issue)


@pytest.mark.parametrize("missing", sorted(REQUIRED_CATALOG_KEYS))
def test_every_controller_enumerated_key_is_required(missing: str) -> None:
    # CT-09 / qa_log A4: the controller's own four keys are the minimal set it needs from ESO — a
    # DEPLOYMENT invariant. Parametrized over all four rather than testing one, because "no per-key
    # special-casing" is precisely the ruling and a single-key test cannot pin it.
    keys = [k for k in SAMPLE_CATALOG_KEYS if k != missing]
    with pytest.raises(CatalogUnavailable) as exc:
        _compose_manifest(SAMPLE_MANIFEST, catalog=fake_secret_catalog(keys))
    assert missing in str(exc.value)
    assert CATALOG_SECRET_NAME in str(exc.value)
    assert "Has ESO synced the catalog?" in str(exc.value)


def test_missing_prd_write_key_is_fatal_even_when_this_env_never_projects_it() -> None:
    # A4's ruling, at the point an implementation would most plausibly get it wrong: three of the
    # four keys are only projected under some conditions, and it is exactly there that a
    # "check what this env actually uses" implementation passes every other test in this file.
    # SAMPLE_CONFIG's kubeAccess is {devWrite: false, prdWrite: false}, so this env would never
    # mount config-prd-write — and the missing key is STILL fatal.
    keys = [k for k in SAMPLE_CATALOG_KEYS if k != "kubeconfig-prd-write"]
    with pytest.raises(CatalogUnavailable) as exc:
        _compose_manifest(SAMPLE_MANIFEST, catalog=fake_secret_catalog(keys))
    message = str(exc.value)
    assert "kubeconfig-prd-write" in message
    # The detail is what the operator reads FIRST — it is the recorded EnvIssue.detail on the create
    # path and the sync 503's `detail`. On exactly this input it must not overclaim: this env never
    # projects the key, so a message saying the controller composes it into every environment would
    # send the operator to a pod that does not have it and teach the per-env model A4 rules out.
    assert "every environment" not in message


def test_missing_github_rw_key_is_fatal_even_without_an_rw_github_level() -> None:
    # The same ruling for the env-var-projected key: GITHUB_CATALOG_KEY is consumed only when the
    # manifest asks for `rw`. A manifest that does not is still refused, because whether THIS env
    # projects the key is not the question — whether the DEPLOYMENT declares it is.
    manifest = {k: v for k, v in SAMPLE_MANIFEST.items() if k != "github"}
    keys = [k for k in SAMPLE_CATALOG_KEYS if k != "github-rw"]
    with pytest.raises(CatalogUnavailable) as exc:
        _compose_manifest(manifest, catalog=fake_secret_catalog(keys))
    assert "github-rw" in str(exc.value)


def test_empty_catalog_is_read_ok_with_no_keys_not_unreadable() -> None:
    # The branch that decides whether the two failure modes stayed split. A Secret that READS FINE
    # but carries no keys is NOT "unreadable": it fails the enumerated-key check, and its message
    # names the missing keys and asks about ESO. Conflating it with the unreadable branch (or the
    # reverse) re-collapses exactly the distinction CT-07 exists for.
    with pytest.raises(CatalogUnavailable) as exc:
        _compose_manifest(SAMPLE_MANIFEST, catalog=fake_secret_catalog(()))
    message = str(exc.value)
    assert "does not exist" not in message  # NOT the unreadable branch
    assert "Has ESO synced the catalog?" in message
    for key in REQUIRED_CATALOG_KEYS:
        assert key in message


def test_deployment_invariant_wins_over_an_unknown_manifest_name() -> None:
    # Both faults at once. Whichever check runs first, the operator must NOT be sent to fix a
    # config file when ESO is the problem — so the outcome is the deployment fault, and the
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


# --- slice 100 / R3: the interim Always-pull invariant (D145 as amended) -----------------------
#     Every container whose image comes from ``controllerConfig`` declares
#     ``imagePullPolicy: Always``. Most get it from the chart's raw ``container`` dict; the three
#     composers that build their dict from scratch declare it from CONFIG_IMAGE_PULL_POLICY.


def _config_sourced_images(config: ControllerConfig) -> set[str]:
    """Every image reference the CONFIG hands to a composed *container* — the scope of the D145
    amendment. Derived from the config rather than listed literally, so a catalog entry (or a whole
    new catalog kind) added later widens the fence automatically.

    The three ImageVolume references (``images.worker`` / ``images.localHome`` / ``images.vsix``)
    are deliberately absent: they are volumes, not containers, and the amendment excludes them by
    name."""
    images = {profile.main_container["image"] for profile in config.profiles.values()}
    images |= {service.container["image"] for service in config.services.values()}
    images |= {toolchain.container["image"] for toolchain in config.toolchains.values()}
    if config.samba is not None:
        images.add(config.samba.image)
    if config.kaniko is not None:
        images.add(config.kaniko.image)
    return images


def _always_pull_config_dict() -> dict:
    """SAMPLE_CONFIG + the samba and image-builder blocks, with ``imagePullPolicy: Always`` written
    INSIDE every raw ``container``/``mainContainer`` dict — i.e. the deployed shape, since that is
    where the chart declares it (slice 100 task 03). The from-scratch composers get no such help,
    which is exactly what the invariant test below isolates."""
    config_dict = copy.deepcopy(SAMPLE_CONFIG)
    config_dict["samba"] = copy.deepcopy(SAMBA_CONFIG_BLOCK)
    config_dict["kaniko"] = copy.deepcopy(IMAGE_BUILDER_CONFIG_BLOCK)
    for profile in config_dict["profiles"].values():
        profile["mainContainer"]["imagePullPolicy"] = "Always"
    for entry in (*config_dict["services"].values(), *config_dict["toolchains"].values()):
        entry["container"]["imagePullPolicy"] = "Always"
    return config_dict


def test_every_config_sourced_container_declares_always_pull() -> None:
    # The invariant, as ONE test: walk every composed container/init container and require
    # ``imagePullPolicy: Always`` on each whose image comes from the config. Deliberately NOT an
    # enumeration of today's from-scratch composers — a container the composer starts emitting
    # later fails this the moment it forgets the key.
    config_dict = _always_pull_config_dict()
    composed = _compose_manifest(
        {**SAMPLE_MANIFEST, "tools": [{"use": "esp-idf"}], "imageBuilder": True},
        config_dict=config_dict,
    )
    catalog_images = _config_sourced_images(ControllerConfig.model_validate(config_dict))
    spec = composed.pod["spec"]

    checked = set()
    for container in [*spec["containers"], *spec["initContainers"]]:
        if container["image"] not in catalog_images:
            continue
        checked.add(container["name"])
        assert container.get("imagePullPolicy") == "Always", container["name"]

    # ...and the walk is not vacuous: it must have reached the three containers built FROM SCRATCH
    # (home-seed, samba and the image builder — the ones the chart cannot reach) as well as the
    # raw-dict passthroughs. The builder is here on the 2026-08-06 ruling: ruling 2's own rationale
    # for per-env opt-in — not paying that pull check on every env start — presumes it declares one.
    assert checked == {
        "dev",
        "home-seed",
        "samba",
        "kaniko",
        "esp-idf",
        "postgres",
        "minio",
    }


def test_from_scratch_composers_declare_always_pull_without_chart_help() -> None:
    # The complement of the test above: with a config that declares NOTHING (stock SAMPLE_CONFIG +
    # the two optional blocks, no imagePullPolicy anywhere), the from-scratch containers still carry
    # the policy — proving it comes from the composer, not from a raw dict the fixture supplied.
    config_dict = copy.deepcopy(SAMPLE_CONFIG)
    config_dict["samba"] = copy.deepcopy(SAMBA_CONFIG_BLOCK)
    config_dict["kaniko"] = copy.deepcopy(IMAGE_BUILDER_CONFIG_BLOCK)
    composed = _compose_manifest(
        {**SAMPLE_MANIFEST, "tools": [{"use": "esp-idf"}], "imageBuilder": True},
        config_dict=config_dict,
    )
    for name in ("home-seed", "samba", "kaniko"):
        assert _sidecar(composed, name)["imagePullPolicy"] == "Always", name
    # the raw-dict containers get nothing injected — the chart owns those (task 03)
    assert "imagePullPolicy" not in composed.pod["spec"]["containers"][0]  # dev
    assert "imagePullPolicy" not in _sidecar(composed, "esp-idf")
    assert "imagePullPolicy" not in _sidecar(composed, "postgres")


def test_raw_container_pull_policy_reaches_service_and_toolchain_sidecars() -> None:
    # The passthrough property task 03 depends on, pinned: ``imagePullPolicy`` declared inside a
    # raw catalog ``container`` dict reaches the composed sidecar unchanged. This is what makes
    # seven of R3's eight IfNotPresent images a chart-only change with no controller code.
    config_dict = copy.deepcopy(SAMPLE_CONFIG)
    config_dict["services"]["postgres"]["container"]["imagePullPolicy"] = "Always"
    config_dict["toolchains"]["esp-idf"]["container"]["imagePullPolicy"] = "Always"
    config_dict["profiles"]["claude-dev"]["mainContainer"]["imagePullPolicy"] = "Always"
    composed = _compose_manifest(
        {**SAMPLE_MANIFEST, "tools": [{"use": "esp-idf"}]}, config_dict=config_dict
    )
    assert composed.pod["spec"]["containers"][0]["imagePullPolicy"] == "Always"  # dev
    assert _sidecar(composed, "postgres")["imagePullPolicy"] == "Always"
    assert _sidecar(composed, "esp-idf")["imagePullPolicy"] == "Always"
    # minio declares none, and the composer synthesizes none for it — passthrough, not injection
    assert "imagePullPolicy" not in _sidecar(composed, "minio")


def test_inline_manifest_tool_gets_no_pull_policy() -> None:
    # CARVE-OUT, asserted as a carve-out so a later reader cannot read it as an oversight: an
    # author-supplied inline ManifestTool image is used as the repo author specifies (D145 excludes
    # these), and ``ManifestTool`` is extra="forbid" with no such field, so the composer adds none.
    tool = _sidecar(_compose_manifest({**SAMPLE_MANIFEST, "tools": [_TOOL]}), "esp-idf")
    assert "imagePullPolicy" not in tool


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
# The exception set, fixed HERE rather than read back out of the composer's output. Two classes:
# the author-chosen manifest.secrets keys (the only non-platform names at HEAD) and the merged
# profile+manifest user set, which this slice adds.
_GUARD_DECLARED_NAMES = {"PROFILE_ONLY", "MANIFEST_ONLY", "OPENAI_API_KEY"}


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
    """The coexistence case: with a profile `env`, a manifest `env` AND `manifest.secrets` all
    declared, every emitted name is either covered by the reserved rule or is one of the names
    this fixture literally declared.

    This proves the guard TOLERATES the user-env class this slice adds without being weakened by
    it — the exception set grew from one class (author-chosen `secrets` keys) to two, and it is
    still a fixed literal, so an unreserved platform var still falls through both arms.
    """
    config_dict = _config_with_profile_env(_GUARD_PROFILE_ENV)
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
    composer = PodComposer(
        config, "kubecoder-prd", fake_secret_catalog(), SAMPLE_DEPLOYMENT_ID
    )
    return composer.compose(
        ENV_ID,
        "pvginkel/DesignAssistant",
        manifest,
        "control-tok",
        f"{ENV_ID}.self-tok",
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
        ENV_ID, "pvginkel/DesignAssistant", "control-tok", f"{ENV_ID}.self-tok", name
    )


def test_the_recovery_pod_is_the_floor_and_nothing_else() -> None:
    # R3's list, asserted item by item: the dev container from the DEPLOYMENT's default profile
    # (image + resources), the env's own dataset (work/ + state/), the tokens Secret, the worker
    # daemon and the tunnel — and nothing else. No sidecars, no Service, no ports.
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
    # out of the ESO catalog Secret, and the worker is told the same (D085), so the floor advertises
    # no cluster access it does not carry.
    assert "kubeconfig" not in vols
    assert [m for m in mounts if m.startswith("kubeconfig")] == []
    worker_env = json.loads(composed.config_map["data"]["env.json"])
    assert worker_env["kubeDevWrite"] is False
    assert worker_env["kubePrdWrite"] is False
    # the env's own declarations reach nothing: no service/tool sidecars, no Service, no ports
    assert composed.service is None
    assert composed.front_services == []
    assert "svc-postgres" not in vols
    assert composed.issues == []  # nothing to degrade — the floor names nothing catalog-backed

    assert worker_env["codeTunnel"]["tunnelName"] == short_tunnel_name(ENV_ID)


def test_the_recovery_pod_carries_the_envs_identity_but_no_configuration() -> None:
    # What "derived from nothing the repo or the catalog says" excludes is the CONFIG FILE and the
    # catalog — not the env's own identity. The dev still lands in their checkout, and the card
    # still names the environment.
    composed = _compose_recovery(name="My Env")
    worker_env = json.loads(composed.config_map["data"]["env.json"])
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
    # exactly when ESO has not materialised the Secret, which is the fault that sent the env here.
    readable = _compose_recovery()
    unreadable = _compose_recovery(catalog=fake_secret_catalog(None))

    assert CATALOG_SECRET_NAME not in json.dumps(readable.pod)
    assert unreadable.pod == readable.pod
    assert unreadable.config_map == readable.config_map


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
