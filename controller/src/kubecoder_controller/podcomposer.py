"""PodComposer — compose the per-env Kubernetes objects (R7).

Pure function from (env-id, repo, manifest, profile, control token) + controller config to
the four objects the controller applies for an environment:

- the **env ConfigMap** (the worker's mounted ``env.json`` = :class:`WorkerEnvConfig`),
- the **per-env control-token Secret** (only the control token; catalog secrets are
  projected by reference, never copied — D031),
- the **env-tier LoadBalancer Service** (app ports + opted-in service ports; holds the
  ``.home`` DNS + LB IP),
- the **env Pod**.

The Pod mirrors the validated ``hack/phase2-worker-testpod/04-pod.yaml`` template, adapted
for the controller model:

- **no ``seed-repo`` init container** — the controller clones the repos onto ZFS itself
  (D045); the worker no longer clones.
- **hostPath**, not a PVC — env pods mount subdirs of ``<zfsHostPath>/<env-id>`` directly
  (D050/R9), so they are not auto-pinned by a PVC; placement is stamped explicitly.
- **``secretKeyRef``** for ``GH_TOKEN`` (catalog ``github-ro``/``github-rw`` by level) and
  the manifest's named secrets — projected by reference from the ESO catalog (D031).
- **placement** (nodeAffinity storage+performance + the performance toleration) and
  **``runAsUser: 1000``** (D050/D056) stamped on.

The shared claude.ai identity + tunnel auth are mounted from a shared ZFS location common to
all envs (the interim shared-identity model — Trello #6 will replace it with a
controller-mediated sync).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from kubecoder_contracts import (
    GithubLevel,
    Manifest,
    ServiceSelector,
    WorkerCodeTunnel,
    WorkerEnvConfig,
    WorkerGithub,
    WorkerPreamble,
)

from . import naming
from .config import ControllerConfig, ProfileConfig
from .constants import env_labels

CONTROL_PORT = 9000
WORKER_ENTRYPOINT = "/opt/kc/venv/bin/kubecoder-worker"
HOME = "/home/ubuntu"
SHARED_SUBDIR = "_shared"  # <zfsHostPath>/_shared/{tunnel-shared,claude-shared}
GITHUB_CATALOG_KEY = {GithubLevel.ro: "github-ro", GithubLevel.rw: "github-rw"}


@dataclass(frozen=True)
class ComposedEnv:
    config_map: dict[str, Any]
    secret: dict[str, Any]
    service: dict[str, Any]
    pod: dict[str, Any]


def short_tunnel_name(env_id: str) -> str:
    """A VS Code tunnel name ≤20 chars (de-risk #3): ``kc-<6hex suffix of env-id>``."""
    return f"kc-{env_id.rsplit('-', 1)[-1]}"[:20]


class PodComposer:
    def __init__(self, config: ControllerConfig, namespace: str, catalog_secret_name: str) -> None:
        self._config = config
        self._namespace = namespace
        self._catalog_secret_name = catalog_secret_name

    def compose(
        self, env_id: str, repo: str, manifest: Manifest, control_token: str
    ) -> ComposedEnv:
        profile = self._config.profile(manifest.profile)
        return ComposedEnv(
            config_map=self._env_config_map(env_id, manifest, profile),
            secret=self._control_secret(env_id, control_token),
            service=self._service(env_id, manifest),
            pod=self._pod(env_id, manifest, profile),
        )

    # --- env.json ConfigMap (the worker input contract) -------------------------------

    def _worker_env(
        self, env_id: str, manifest: Manifest, profile: ProfileConfig
    ) -> WorkerEnvConfig:
        tunnel = None
        if "code-tunnel" in profile.capabilities:
            auto_start = (
                manifest.code_tunnel.auto_start
                if manifest.code_tunnel is not None
                else profile.code_tunnel.auto_start
            )
            tunnel = WorkerCodeTunnel(auto_start=auto_start, tunnel_name=short_tunnel_name(env_id))
        return WorkerEnvConfig(
            env_id=env_id,
            cwd=manifest.cwd,
            github=WorkerGithub(level=manifest.capabilities.github),
            code_tunnel=tunnel,
            preamble=WorkerPreamble(facts=manifest.preamble.facts),
            setup=manifest.setup,
            control_port=CONTROL_PORT,
        )

    def _env_config_map(
        self, env_id: str, manifest: Manifest, profile: ProfileConfig
    ) -> dict[str, Any]:
        env_json = self._worker_env(env_id, manifest, profile).model_dump_json(by_alias=True)
        return {
            "apiVersion": "v1",
            "kind": "ConfigMap",
            "metadata": self._meta(naming.env_config_map_name(env_id), env_id),
            "data": {"env.json": env_json},
        }

    # --- per-env control-token Secret --------------------------------------------------

    def _control_secret(self, env_id: str, control_token: str) -> dict[str, Any]:
        return {
            "apiVersion": "v1",
            "kind": "Secret",
            "metadata": self._meta(naming.control_secret_name(env_id), env_id),
            "type": "Opaque",
            "stringData": {"controlToken": control_token},
        }

    # --- env-tier LoadBalancer Service -------------------------------------------------

    def _service(self, env_id: str, manifest: Manifest) -> dict[str, Any]:
        ports: list[dict[str, Any]] = [
            {"name": p.name, "port": p.port, "targetPort": p.port} for p in manifest.ports
        ]
        for name, expose in _normalized_services(manifest):
            for port in expose:
                ports.append({"name": f"{name}-{port}", "port": port, "targetPort": port})
        meta = self._meta(naming.service_name(env_id), env_id)
        meta["annotations"] = {"dns.webathome.org/hostname": naming.dns_name(env_id)}
        return {
            "apiVersion": "v1",
            "kind": "Service",
            "metadata": meta,
            "spec": {
                "type": "LoadBalancer",
                "selector": env_labels(env_id),
                "ports": ports,
            },
        }

    # --- the env Pod -------------------------------------------------------------------

    def _pod(self, env_id: str, manifest: Manifest, profile: ProfileConfig) -> dict[str, Any]:
        init_containers = [
            self._service_sidecar(name) for name, _ in _normalized_services(manifest)
        ]
        init_containers.append(_worker_app_init(self._config.images.worker))
        return {
            "apiVersion": "v1",
            "kind": "Pod",
            "metadata": self._meta(naming.pod_name(env_id), env_id),
            "spec": {
                "restartPolicy": "Always",
                "securityContext": {"runAsUser": 1000, "runAsGroup": 1000, "fsGroup": 1000},
                "affinity": self._affinity(),
                "tolerations": self._tolerations(),
                "initContainers": init_containers,
                "containers": [self._dev_container(env_id, manifest, profile)],
                "volumes": self._volumes(env_id),
            },
        }

    def _dev_container(
        self, env_id: str, manifest: Manifest, profile: ProfileConfig
    ) -> dict[str, Any]:
        container = dict(profile.main_container)  # the profile's k8s container spec (D030)
        container["args"] = [WORKER_ENTRYPOINT]
        container["env"] = self._dev_env(env_id, manifest)
        container["ports"] = [{"containerPort": CONTROL_PORT, "name": "control"}] + [
            {"containerPort": p.port, "name": p.name} for p in manifest.ports
        ]
        container["readinessProbe"] = {
            "httpGet": {"path": "/readyz", "port": CONTROL_PORT},
            "initialDelaySeconds": 5,
            "periodSeconds": 5,
            "failureThreshold": 60,
        }
        container["volumeMounts"] = self._dev_mounts()
        return container

    def _dev_env(self, env_id: str, manifest: Manifest) -> list[dict[str, Any]]:
        env: list[dict[str, Any]] = [
            {"name": "HOME", "value": HOME},
            {
                "name": "PATH",
                "value": (
                    f"{HOME}/.local/bin:/usr/local/sbin:/usr/local/bin"
                    ":/usr/sbin:/usr/bin:/sbin:/bin"
                ),
            },
            {"name": "KUBECODER_ENV_JSON", "value": "/etc/kubecoder/env.json"},
            {"name": "KUBECODER_CONTROL_PORT", "value": str(CONTROL_PORT)},
            {"name": "KUBECODER_WORK_ROOT", "value": "/work"},
            {"name": "KUBECODER_STATUS_FILE", "value": "/work/.kubecoder/worker-status.json"},
            {"name": "VSCODE_CLI_DATA_DIR", "value": f"{HOME}/.vscode-cli-data"},
            {"name": "KUBECODER_TUNNEL_AUTH_DIR", "value": "/var/lib/kubecoder/tunnel-shared"},
            {
                "name": "KUBECODER_CLAUDE_AUTH_FILE",
                "value": "/var/lib/kubecoder/claude-shared/.credentials.json",
            },
            {"name": "VSCODE_CLI_USE_FILE_KEYCHAIN", "value": "1"},
            {"name": "VSCODE_CLI_DISABLE_KEYCHAIN_ENCRYPT", "value": "1"},
            self._secret_ref(
                "KUBECODER_CONTROL_TOKEN", naming.control_secret_name(env_id), "controlToken"
            ),
        ]
        # GH_TOKEN by github level, projected from the ESO catalog (D031).
        catalog_key = GITHUB_CATALOG_KEY.get(manifest.capabilities.github)
        if catalog_key is not None:
            env.append(self._catalog_ref("GH_TOKEN", catalog_key))
        # The manifest's named secrets: ENV_VAR -> catalog key (D031).
        for env_var, catalog_name in manifest.secrets.items():
            env.append(self._catalog_ref(env_var, catalog_name))
        return env

    def _dev_mounts(self) -> list[dict[str, Any]]:
        return [
            {"name": "worker-app", "mountPath": "/opt/kc"},
            {"name": "env-config", "mountPath": "/etc/kubecoder"},
            {"name": "work", "mountPath": "/work"},
            {"name": "claude", "mountPath": f"{HOME}/.claude"},
            {"name": "tunnel-shared", "mountPath": "/var/lib/kubecoder/tunnel-shared"},
            {"name": "claude-shared", "mountPath": "/var/lib/kubecoder/claude-shared"},
            {"name": "tunnel-data", "mountPath": f"{HOME}/.vscode-cli-data"},
        ]

    def _volumes(self, env_id: str) -> list[dict[str, Any]]:
        host = self._config.storage.zfs_host_path
        env_root = f"{host}/{env_id}"
        shared_root = f"{host}/{SHARED_SUBDIR}"
        return [
            {"name": "worker-app", "emptyDir": {}},
            {"name": "tunnel-data", "emptyDir": {}},
            {"name": "env-config", "configMap": {"name": naming.env_config_map_name(env_id)}},
            _host_path("work", f"{env_root}/work"),
            _host_path("claude", f"{env_root}/claude"),
            _host_path("tunnel-shared", f"{shared_root}/tunnel-shared"),
            _host_path("claude-shared", f"{shared_root}/claude-shared"),
        ]

    def _service_sidecar(self, name: str) -> dict[str, Any]:
        service = self._config.services[name]
        container = dict(service.container)
        container.setdefault("name", name)
        container["restartPolicy"] = "Always"  # native sidecar
        return container

    # --- placement ---------------------------------------------------------------------

    def _affinity(self) -> dict[str, Any]:
        terms = [
            {"key": a.key, "operator": "In", "values": [a.value]}
            for a in self._config.placement.node_affinity
        ]
        return {
            "nodeAffinity": {
                "requiredDuringSchedulingIgnoredDuringExecution": {
                    "nodeSelectorTerms": [{"matchExpressions": terms}]
                }
            }
        }

    def _tolerations(self) -> list[dict[str, Any]]:
        return [t.model_dump(exclude_none=True) for t in self._config.placement.tolerations]

    # --- helpers -----------------------------------------------------------------------

    def _meta(self, name: str, env_id: str) -> dict[str, Any]:
        return {"name": name, "namespace": self._namespace, "labels": env_labels(env_id)}

    def _secret_ref(self, env_var: str, secret_name: str, key: str) -> dict[str, Any]:
        return {"name": env_var, "valueFrom": {"secretKeyRef": {"name": secret_name, "key": key}}}

    def _catalog_ref(self, env_var: str, key: str) -> dict[str, Any]:
        return {
            "name": env_var,
            "valueFrom": {"secretKeyRef": {"name": self._catalog_secret_name, "key": key}},
        }


def _normalized_services(manifest: Manifest) -> list[tuple[str, list[int]]]:
    result: list[tuple[str, list[int]]] = []
    for entry in manifest.services:
        if isinstance(entry, ServiceSelector):
            result.append((entry.use, list(entry.expose)))
        else:
            result.append((entry, []))
    return result


def _host_path(name: str, path: str) -> dict[str, Any]:
    return {"name": name, "hostPath": {"path": path, "type": "DirectoryOrCreate"}}


def _worker_app_init(worker_image: str) -> dict[str, Any]:
    # Map the self-contained /opt/kc bundle into the shared emptyDir (D055). Runs as root so
    # cp -a preserves the root-owned tree; the copy is world-readable for the uid-1000 main.
    return {
        "name": "worker-app",
        "image": worker_image,
        "securityContext": {"runAsUser": 0},
        "command": ["sh", "-c", "cp -a /opt/kc/. /dst/"],
        "volumeMounts": [{"name": "worker-app", "mountPath": "/dst"}],
    }
