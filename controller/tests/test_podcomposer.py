from __future__ import annotations

import copy
import json

import pytest

from kubecoder_contracts import Manifest
from kubecoder_controller.config import ControllerConfig
from kubecoder_controller.manifest_reader import ManifestInvalid
from kubecoder_controller.podcomposer import PodComposer, short_tunnel_name

from .conftest import SAMPLE_CONFIG, SAMPLE_MANIFEST

ENV_ID = "pvginkel-designassistant-abc123"

# A minimal valid tool declaration (the slice-016 contract applies command=["cat"]/tty=True and
# enforces resources.limits.memory).
_TOOL = {
    "name": "esp-idf",
    "image": "registry:5000/esp-idf:latest",
    "resources": {"limits": {"memory": "1Gi"}},
}


def _compose():
    config = ControllerConfig.model_validate(SAMPLE_CONFIG)
    manifest = Manifest.model_validate(SAMPLE_MANIFEST)
    composer = PodComposer(config, "kubecoder-prd", "kubecoder-secret-catalog")
    return composer.compose(ENV_ID, "pvginkel/DesignAssistant", manifest, "control-tok")


def _compose_manifest(manifest_dict, *, config_dict=None):
    config = ControllerConfig.model_validate(config_dict or SAMPLE_CONFIG)
    manifest = Manifest.model_validate(manifest_dict)
    composer = PodComposer(config, "kubecoder-prd", "kubecoder-secret-catalog")
    return composer.compose(ENV_ID, "pvginkel/DesignAssistant", manifest, "control-tok")


def _worker_app_command(pod) -> str:
    inits = {c["name"]: c for c in pod["spec"]["initContainers"]}
    return " ".join(inits["worker-app"]["command"])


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
    worker_cmd = inits["worker-app"]["command"][-1]
    assert "cp -a /opt/kubecoder-worker/worker /dst/worker" in worker_cmd
    # the cexec symlink is staged beside the binary in the writable worker-app area (D079)
    assert "ln -s worker /dst/cexec" in worker_cmd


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
    # cexec on PATH: /opt/kubecoder-worker is prepended (D079)
    assert env["PATH"]["value"].startswith("/opt/kubecoder-worker:")
    # the env's own pod name from the downward API, for cexec (D077/D079)
    assert env["POD_NAME"]["valueFrom"]["fieldRef"]["fieldPath"] == "metadata.name"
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


# --- tool sidecars (D078) --------------------------------------------------------------


def test_tool_sidecar_native_and_named() -> None:
    # CT-01: a declared tool yields a native sidecar named exactly the tool name, carrying its
    # declared image/args/workingDir/env/resources + the slice-016 keep-alive defaults.
    tool = {
        "name": "esp-idf",
        "image": "registry:5000/esp-idf:latest",
        "args": ["--flag"],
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
    assert sidecar["command"] == ["cat"]  # slice-016 keep-alive default
    assert sidecar["tty"] is True  # slice-016 keep-alive default
    assert sidecar["args"] == ["--flag"]
    assert sidecar["workingDir"] == "/work/firmware"
    assert sidecar["env"] == [{"name": "IDF_TARGET", "value": "esp32"}]
    assert sidecar["resources"] == {"limits": {"memory": "2Gi"}}


def test_tool_sidecar_omits_workingdir_and_env_when_absent() -> None:
    # The minimal tool (no workingDir, no env) emits neither key (omit-when-empty).
    pod = _compose_manifest({**SAMPLE_MANIFEST, "tools": [_TOOL]}).pod
    sidecar = {c["name"]: c for c in pod["spec"]["initContainers"]}["esp-idf"]
    assert "workingDir" not in sidecar
    assert "env" not in sidecar


def test_tool_sidecar_mounts_work_and_home() -> None:
    # CT-02: the tool mounts exactly work->/work and home-><home path>, and carries no
    # per-container runAsUser (it inherits the pod-level securityContext = env uid).
    pod = _compose_manifest({**SAMPLE_MANIFEST, "tools": [_TOOL]}).pod
    sidecar = {c["name"]: c for c in pod["spec"]["initContainers"]}["esp-idf"]
    mounts = {m["name"]: m["mountPath"] for m in sidecar["volumeMounts"]}
    assert mounts == {"work": "/work", "home": "/home/ubuntu"}
    assert "securityContext" not in sidecar  # no per-container runAsUser


def test_tool_sidecar_no_home_overlays() -> None:
    # CT-03: the tool mounts none of the dev-container home overlays, env-config, or worker-app.
    pod = _compose_manifest({**SAMPLE_MANIFEST, "tools": [_TOOL]}).pod
    sidecar = {c["name"]: c for c in pod["spec"]["initContainers"]}["esp-idf"]
    mount_names = {m["name"] for m in sidecar["volumeMounts"]}
    forbidden = {
        "home-local",
        "home-cache",
        "home-npm",
        "home-npm-global",
        "home-vscode-cli-data",
        "env-config",
        "worker-app",
    }
    assert mount_names.isdisjoint(forbidden)


@pytest.mark.parametrize("reserved", ["dev", "home-seed", "worker-app"])
def test_tool_name_collision_rejected(reserved: str) -> None:
    # CT-04: a tool named after a controller-emitted container (the dev container name 'dev' or
    # an init name) is rejected as a manifest validation error from compose().
    tool = {**_TOOL, "name": reserved}
    with pytest.raises(ManifestInvalid):
        _compose_manifest({**SAMPLE_MANIFEST, "tools": [tool]})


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


# --- per-env exec RBAC (D077) ----------------------------------------------------------


def test_per_env_rbac_composed() -> None:
    # CT-05: every env composes a ServiceAccount + Role + RoleBinding named kc-env-<env-id>; the
    # Role has exactly one rule (create pods/exec, resourceNames=[pod]); all carry env-id+managed
    # labels; the RoleBinding names the SA + Role.
    composed = _compose()
    name = f"kc-env-{ENV_ID}"

    sa = composed.service_account
    assert sa["kind"] == "ServiceAccount"
    assert sa["metadata"]["name"] == name
    assert sa["metadata"]["labels"]["homelab.local/env-id"] == ENV_ID
    assert sa["metadata"]["labels"]["app.kubernetes.io/managed-by"] == "kubecoder"
    # token stays auto-mounted — never disabled
    assert "automountServiceAccountToken" not in sa

    role = composed.role
    assert role["kind"] == "Role"
    assert role["apiVersion"] == "rbac.authorization.k8s.io/v1"
    assert role["metadata"]["name"] == name
    assert role["metadata"]["labels"]["homelab.local/env-id"] == ENV_ID
    assert role["rules"] == [
        {
            "apiGroups": [""],
            "resources": ["pods/exec"],
            "verbs": ["create"],
            "resourceNames": [ENV_ID],  # naming.pod_name(env_id) == env_id
        }
    ]

    rb = composed.role_binding
    assert rb["kind"] == "RoleBinding"
    assert rb["metadata"]["name"] == name
    assert rb["metadata"]["labels"]["homelab.local/env-id"] == ENV_ID
    assert rb["subjects"] == [
        {"kind": "ServiceAccount", "name": name, "namespace": "kubecoder-prd"}
    ]
    assert rb["roleRef"] == {
        "apiGroup": "rbac.authorization.k8s.io",
        "kind": "Role",
        "name": name,
    }


def test_pod_sets_service_account_name() -> None:
    # CT-06 (composition half): the pod sets serviceAccountName to the per-env SA, unconditional,
    # and never disables the auto-mounted token anywhere.
    pod = _compose().pod
    assert pod["spec"]["serviceAccountName"] == f"kc-env-{ENV_ID}"
    assert "automountServiceAccountToken" not in pod["spec"]
    for container in pod["spec"]["containers"] + pod["spec"]["initContainers"]:
        assert container.get("automountServiceAccountToken") is not False


def test_dev_container_pod_name_downward_api() -> None:
    # CT-08: the dev container carries POD_NAME from the downward API (fieldRef metadata.name).
    dev = _compose().pod["spec"]["containers"][0]
    env = {e["name"]: e for e in dev["env"]}
    assert env["POD_NAME"]["valueFrom"]["fieldRef"]["fieldPath"] == "metadata.name"


def test_cexec_symlink_and_path() -> None:
    # CT-09: the worker-app init stages cexec as a relative symlink beside the binary (still
    # copies the binary), the dev PATH leads with /opt/kubecoder-worker, and cexec is NOT under
    # ~/.local/bin.
    pod = _compose().pod
    worker_cmd = _worker_app_command(pod)
    assert "cp -a /opt/kubecoder-worker/worker /dst/worker" in worker_cmd
    assert "ln -s worker /dst/cexec" in worker_cmd
    dev = pod["spec"]["containers"][0]
    path = {e["name"]: e for e in dev["env"]}["PATH"]["value"]
    assert path.startswith("/opt/kubecoder-worker:")
    assert ".local/bin/cexec" not in worker_cmd
    assert ".local/bin/cexec" not in path


def test_no_tools_still_gets_rbac_and_no_extra_containers() -> None:
    # RE-01: an env with no tools composes its dev container + the per-env SA/Role/RoleBinding,
    # POD_NAME, and the cexec symlink, and adds no tool containers beyond the service sidecars /
    # home-seed / worker-app.
    composed = _compose()  # SAMPLE_MANIFEST declares no tools
    pod = composed.pod
    init_names = {c["name"] for c in pod["spec"]["initContainers"]}
    assert init_names == {"minio", "postgres", "home-seed", "worker-app"}

    assert composed.service_account["metadata"]["name"] == f"kc-env-{ENV_ID}"
    assert composed.role["metadata"]["name"] == f"kc-env-{ENV_ID}"
    assert composed.role_binding["metadata"]["name"] == f"kc-env-{ENV_ID}"

    dev = pod["spec"]["containers"][0]
    env = {e["name"]: e for e in dev["env"]}
    assert env["POD_NAME"]["valueFrom"]["fieldRef"]["fieldPath"] == "metadata.name"
    assert "ln -s worker /dst/cexec" in _worker_app_command(pod)
