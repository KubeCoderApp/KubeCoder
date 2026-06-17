from __future__ import annotations

import json

from kubecoder_contracts import Manifest
from kubecoder_controller.config import ControllerConfig
from kubecoder_controller.podcomposer import PodComposer, short_tunnel_name

from .conftest import SAMPLE_CONFIG, SAMPLE_MANIFEST

ENV_ID = "pvginkel-designassistant-abc123"


def _compose():
    config = ControllerConfig.model_validate(SAMPLE_CONFIG)
    manifest = Manifest.model_validate(SAMPLE_MANIFEST)
    composer = PodComposer(config, "kubecoder-prd", "kubecoder-secret-catalog")
    return composer.compose(ENV_ID, "pvginkel/DesignAssistant", manifest, "control-tok")


def test_short_tunnel_name() -> None:
    name = short_tunnel_name(ENV_ID)
    assert name == "kc-abc123"
    assert len(name) <= 20


def test_env_config_map_is_worker_contract() -> None:
    composed = _compose()
    assert composed.config_map["metadata"]["name"] == f"{ENV_ID}-env"
    env = json.loads(composed.config_map["data"]["env.json"])
    assert env["envId"] == ENV_ID
    assert env["cwd"] == "DesignAssistant"
    assert env["github"]["level"] == "rw"
    assert env["codeTunnel"]["autoStart"] is True
    assert env["codeTunnel"]["tunnelName"] == "kc-abc123"
    assert env["controlPort"] == 9000


def test_control_secret() -> None:
    composed = _compose()
    assert composed.secret["metadata"]["name"] == f"{ENV_ID}-control"
    assert composed.secret["stringData"] == {"controlToken": "control-tok"}


def test_service_ports_and_dns() -> None:
    svc = _compose().service
    assert svc["spec"]["type"] == "LoadBalancer"
    assert svc["metadata"]["annotations"]["dns.webathome.org/hostname"] == f"{ENV_ID}.home"
    assert svc["spec"]["selector"]["homelab.local/env-id"] == ENV_ID
    port_names = {p["name"] for p in svc["spec"]["ports"]}
    assert "web" in port_names  # app port
    assert "minio-9000" in port_names  # opted-in service port
    assert "postgres-5432" not in port_names  # not exposed


def test_pod_placement_and_security() -> None:
    pod = _compose().pod
    spec = pod["spec"]
    assert spec["securityContext"]["runAsUser"] == 1000
    terms = spec["affinity"]["nodeAffinity"][
        "requiredDuringSchedulingIgnoredDuringExecution"
    ]["nodeSelectorTerms"][0]["matchExpressions"]
    keys = {t["key"]: t["values"][0] for t in terms}
    assert keys == {"homelab.local/storage": "zpool5", "homelab.local/performance": "high"}
    assert spec["tolerations"][0]["key"] == "homelab.local/performance"
    assert spec["tolerations"][0]["effect"] == "NoSchedule"


def test_pod_init_containers() -> None:
    pod = _compose().pod
    inits = {c["name"]: c for c in pod["spec"]["initContainers"]}
    # service sidecars are native (restartPolicy: Always); worker-app maps the bundle in
    assert inits["minio"]["restartPolicy"] == "Always"
    assert inits["postgres"]["restartPolicy"] == "Always"
    assert inits["worker-app"]["securityContext"]["runAsUser"] == 0
    assert "cp -a /opt/kc/." in inits["worker-app"]["command"][-1]


def test_dev_container_env_and_mounts() -> None:
    pod = _compose().pod
    dev = pod["spec"]["containers"][0]
    assert dev["args"] == ["/opt/kc/venv/bin/kubecoder-worker"]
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

    mounts = {m["name"]: m["mountPath"] for m in dev["volumeMounts"]}
    assert mounts["work"] == "/work"
    assert mounts["claude"] == "/home/ubuntu/.claude"
    assert mounts["worker-app"] == "/opt/kc"


def test_pod_volumes_hostpaths() -> None:
    pod = _compose().pod
    vols = {v["name"]: v for v in pod["spec"]["volumes"]}
    assert vols["work"]["hostPath"]["path"] == f"/zpool-dev/{ENV_ID}/work"
    assert vols["claude"]["hostPath"]["path"] == f"/zpool-dev/{ENV_ID}/claude"
    assert vols["tunnel-shared"]["hostPath"]["path"] == "/zpool-dev/_shared/tunnel-shared"
    assert vols["claude-shared"]["hostPath"]["path"] == "/zpool-dev/_shared/claude-shared"
    assert vols["worker-app"]["emptyDir"] == {}
    assert vols["env-config"]["configMap"]["name"] == f"{ENV_ID}-env"


def test_no_seed_repo_init() -> None:
    # Per D045 the controller clones; the env pod has no seed-repo init container.
    pod = _compose().pod
    assert "seed-repo" not in {c["name"] for c in pod["spec"]["initContainers"]}


def test_github_none_omits_gh_token() -> None:
    config = ControllerConfig.model_validate(SAMPLE_CONFIG)
    manifest = Manifest.model_validate({**SAMPLE_MANIFEST, "capabilities": {"github": "none"}})
    composer = PodComposer(config, "kubecoder-prd", "kubecoder-secret-catalog")
    pod = composer.compose(ENV_ID, "pvginkel/DA", manifest, "tok").pod
    env_names = {e["name"] for e in pod["spec"]["containers"][0]["env"]}
    assert "GH_TOKEN" not in env_names
