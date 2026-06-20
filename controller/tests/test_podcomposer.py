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


def test_env_config_map_carries_packages() -> None:
    # A manifest declaring apt packages must carry them through to the worker's env.json,
    # so the worker has the names to install (slice 005 LV-01).
    config = ControllerConfig.model_validate(SAMPLE_CONFIG)
    manifest = Manifest.model_validate({**SAMPLE_MANIFEST, "packages": ["cowsay"]})
    composer = PodComposer(config, "kubecoder-prd", "kubecoder-secret-catalog")
    composed = composer.compose(ENV_ID, "pvginkel/DesignAssistant", manifest, "tok")
    env = json.loads(composed.config_map["data"]["env.json"])
    assert env["packages"] == ["cowsay"]


def test_env_config_map_packages_empty_by_default() -> None:
    # A manifest with no packages yields an empty list (unchanged behaviour).
    env = json.loads(_compose().config_map["data"]["env.json"])
    assert env["packages"] == []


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
    # service sidecars are native (restartPolicy: Always); worker-app copies the binary in
    assert inits["minio"]["restartPolicy"] == "Always"
    assert inits["postgres"]["restartPolicy"] == "Always"
    assert inits["worker-app"]["securityContext"]["runAsUser"] == 0
    assert "cp -a /opt/kubecoder-worker/worker /dst/worker" in inits["worker-app"]["command"][-1]


def test_no_opt_kc_path_survives_composition() -> None:
    # Net invariant (D068): the old /opt/kc bundle delivery is gone — the single static binary
    # is copied into and exec'd from /opt/kubecoder-worker. Scan all three delivery surfaces so
    # this can't pass vacuously: the worker-app init command, the dev-container args, and the
    # dev-container worker-app mountPath.
    pod = _compose().pod
    inits = {c["name"]: c for c in pod["spec"]["initContainers"]}
    dev = pod["spec"]["containers"][0]
    dev_mounts = {m["name"]: m["mountPath"] for m in dev["volumeMounts"]}

    init_command = " ".join(inits["worker-app"]["command"])
    dev_args = " ".join(dev["args"])
    worker_app_mount = dev_mounts["worker-app"]

    for surface in (init_command, dev_args, worker_app_mount):
        assert "/opt/kc" not in surface, f"/opt/kc survived composition in: {surface!r}"


def test_service_data_persistence() -> None:
    # A service with a dataPath gets its env subfolder hostPath-mounted into the sidecar so
    # its data survives a pod restart; a service without one stays ephemeral.
    composed = _compose()
    pod = composed.pod
    inits = {c["name"]: c for c in pod["spec"]["initContainers"]}
    vols = {v["name"]: v for v in pod["spec"]["volumes"]}

    # postgres (dataPath set) — hostPath volume + a matching volumeMount
    assert vols["svc-postgres"]["hostPath"]["path"] == f"/zpool-dev/{ENV_ID}/postgres"
    pg_mounts = {m["name"]: m["mountPath"] for m in inits["postgres"]["volumeMounts"]}
    assert pg_mounts["svc-postgres"] == "/var/lib/postgresql/data"

    # minio (no dataPath) — no persistent volume, no mount (ephemeral)
    assert "svc-minio" not in vols
    assert "volumeMounts" not in inits["minio"]


def test_home_seed_init_container() -> None:
    # The home-seed init copies the image's overlay dirs + dotfiles without shadowing them:
    # runs the dev image, stages overlays into emptyDirs, writes dotfiles to the shared home.
    pod = _compose().pod
    seed = {c["name"]: c for c in pod["spec"]["initContainers"]}["home-seed"]
    assert seed["image"] == "registry:5000/kube-coder-dev:latest"
    assert seed["securityContext"]["runAsUser"] == 0  # cp -a needs root to preserve onto emptyDirs
    script = seed["command"][-1]
    # the script loops over the overlay dirs / dotfiles, reading the image home, writing the
    # emptyDir stage (overlays) and the shared home (dotfiles)
    # .local is no longer seeded — it's a k8s ImageVolume (see test_pod_volumes_hostpaths)
    assert "for d in .cache .npm .npm-global;" in script
    assert ".local" not in script
    assert 'cp -a "/home/ubuntu/$d/." "/seed/$d/"' in script
    assert "for f in .bash_logout .bashrc .npmrc .profile;" in script
    assert 'cp -a "/home/ubuntu/$f" "/shared-home/$f"' in script
    seed_mounts = {m["name"]: m["mountPath"] for m in seed["volumeMounts"]}
    # the shared home is mounted ASIDE (not over /home/ubuntu) so the image originals show
    assert seed_mounts["home"] == "/shared-home"
    assert "home-local" not in seed_mounts  # .local is not seeded any more
    assert seed_mounts["home-npm-global"] == "/seed/.npm-global"
    # it must NOT mount the shared home over /home/ubuntu, or the image's home is shadowed
    assert "/home/ubuntu" not in set(seed_mounts.values())


def test_dev_container_env_and_mounts() -> None:
    pod = _compose().pod
    dev = pod["spec"]["containers"][0]
    assert dev["args"] == ["/opt/kubecoder-worker/worker"]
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
    assert env["VSCODE_CLI_DATA_DIR"]["value"] == "/home/ubuntu/.vscode-cli-data"
    # the two auth env vars went away with the shared-home model (D061)
    assert "KUBECODER_CLAUDE_AUTH_FILE" not in env
    assert "KUBECODER_TUNNEL_AUTH_DIR" not in env

    mounts = {m["name"]: m["mountPath"] for m in dev["volumeMounts"]}
    assert mounts["work"] == "/work"
    assert mounts["worker-app"] == "/opt/kubecoder-worker"
    # the single shared home + per-pod overlays on top of it
    assert mounts["home"] == "/home/ubuntu"
    assert mounts["home-cache"] == "/home/ubuntu/.cache"
    assert mounts["home-local"] == "/home/ubuntu/.local"
    assert mounts["home-npm-global"] == "/home/ubuntu/.npm-global"
    assert mounts["home-vscode-cli-data"] == "/home/ubuntu/.vscode-cli-data"
    assert "claude" not in mounts  # no per-env ~/.claude mount any more


def test_pod_volumes_hostpaths() -> None:
    pod = _compose().pod
    vols = {v["name"]: v for v in pod["spec"]["volumes"]}
    assert vols["work"]["hostPath"]["path"] == f"/zpool-dev/{ENV_ID}/work"
    # the shared home is one folder under <zfs-host>/system, NOT per-env
    assert vols["home"]["hostPath"]["path"] == "/zpool-dev/system/home"
    # .local is a k8s ImageVolume mounting the local-home image's root (no subPath)
    assert (
        vols["home-local"]["image"]["reference"]
        == "registry:5000/kube-coder-dev-local-home:latest"
    )
    # the other overlays stay per-pod emptyDirs, not hostPaths
    assert vols["home-vscode-cli-data"]["emptyDir"] == {}
    assert vols["worker-app"]["emptyDir"] == {}
    assert vols["env-config"]["configMap"]["name"] == f"{ENV_ID}-env"
    # the removed per-env claude + _shared hostPaths are gone
    assert "claude" not in vols
    assert "tunnel-shared" not in vols
    assert "claude-shared" not in vols


def test_no_seed_repo_init() -> None:
    # Per D045 the controller clones; the env pod has no seed-repo init container.
    pod = _compose().pod
    assert "seed-repo" not in {c["name"] for c in pod["spec"]["initContainers"]}


def test_no_ports_yields_no_service() -> None:
    # A bare env (default manifest: no app ports, no exposed service ports) gets no Service —
    # a LoadBalancer with an empty spec.ports is rejected by the API server.
    config = ControllerConfig.model_validate(SAMPLE_CONFIG)
    manifest = Manifest.model_validate({"cwd": "Animals", "capabilities": {"github": "rw"}})
    composed = PodComposer(config, "kubecoder-prd", "kubecoder-secret-catalog").compose(
        ENV_ID, "pvginkel/Animals", manifest, "tok"
    )
    assert composed.service is None


def test_github_none_omits_gh_token() -> None:
    config = ControllerConfig.model_validate(SAMPLE_CONFIG)
    manifest = Manifest.model_validate({**SAMPLE_MANIFEST, "capabilities": {"github": "none"}})
    composer = PodComposer(config, "kubecoder-prd", "kubecoder-secret-catalog")
    pod = composer.compose(ENV_ID, "pvginkel/DA", manifest, "tok").pod
    env_names = {e["name"] for e in pod["spec"]["containers"][0]["env"]}
    assert "GH_TOKEN" not in env_names
