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
- **``secretKeyRef``** for ``GH_TOKEN`` (catalog ``github-rw`` by level) and
  the manifest's named secrets — projected by reference from the ESO catalog (D031).
- **placement** (nodeAffinity storage+performance + the performance toleration) and
  **``runAsUser``** = the configured home uid (D050/D056/D061) stamped on.

The env home is a **single shared ZFS folder** mounted at ``/home/<user>`` on every env pod
(D061): one box, many shells. It holds the shared claude.ai credential, ``~/.claude``, and
``~/.claude.json`` (incl. the operator's MCP config). ``.local`` is a Kubernetes
**ImageVolume** mounting the local-home image's root directly at ``$HOME/.local`` (no
``subPath``) — the kubelet distributes ``.local`` (where ``.local/bin/claude`` lives) instead
of the home-seed init. The other dirs that must reflect the image rather than the shared home
(``.cache``/``.npm``/``.npm-global``) are **per-pod ``emptyDir`` overlays** seeded from the
image by an init container, and ``.vscode-cli-data`` is a per-pod overlay because the VS Code
tunnel doesn't tolerate concurrent writers. The four shell dotfiles are copied from the image
into the shared home at start (k8s can't mount-overlay a single file).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from kubecoder_contracts import (
    GithubLevel,
    Manifest,
    ManifestTool,
    ServiceSelector,
    WorkerCodeTunnel,
    WorkerEnvConfig,
    WorkerGithub,
    WorkerPreamble,
)

from . import naming
from .config import ControllerConfig, ProfileConfig
from .constants import env_labels
from .manifest_reader import ManifestInvalid

CONTROL_PORT = 44555  # the worker's in-pod control API; high/reserved so it never collides
# with a catalog service (e.g. MinIO's 9000) or an app port in the shared pod network namespace.
WORKER_ENTRYPOINT = "/opt/kubecoder-worker/worker"
GITHUB_CATALOG_KEY = {GithubLevel.rw: "github-rw"}

# Per-pod emptyDir overlays seeded from the image's home at start, so an image/Claude bump
# actually takes effect instead of being shadowed by the shared home (D061). ``.local`` is
# NOT here — it's a Kubernetes ImageVolume mounting the local-home image's root (see
# LOCAL_OVERLAY_DIRNAME / _volumes), not an emptyDir, and is not seeded.
HOME_OVERLAY_DIRS = (".cache", ".npm", ".npm-global")
# ``.local`` is distributed as a k8s ImageVolume (the local-home image's root is its contents),
# mounted at ``$HOME/.local`` with no subPath — not an emptyDir, and not seeded.
LOCAL_OVERLAY_DIRNAME = ".local"
# The VS Code tunnel's working copy — a per-pod overlay (it can't share writers); seeded from
# the shared home's tunnel login by the worker.
VSCODE_DATA_DIRNAME = ".vscode-cli-data"
# Single dotfiles the image owns; copied into the shared home at start (a dir overlay can't
# project an individual file).
HOME_DOTFILES = (".bash_logout", ".bashrc", ".npmrc", ".profile")
# Where the home-seed init container stages the image's overlay dirs / sees the shared home.
_SEED_STAGE = "/seed"
_SHARED_HOME_STAGE = "/shared-home"

# The init-container names the composer emits, factored so the reserved-name collision check
# (a tool name must not shadow one of these) and the emitting code share one source.
HOME_SEED_NAME = "home-seed"
WORKER_APP_NAME = "worker-app"


@dataclass(frozen=True)
class ComposedEnv:
    config_map: dict[str, Any]
    secret: dict[str, Any]
    # None when the env exposes no ports — a LoadBalancer Service with no ``spec.ports`` is
    # invalid, and a port-less env (e.g. a bare claude-dev env reached only via the tunnel)
    # has nothing to front. A later manifest that adds ports gets a Service on the next bring-up.
    service: dict[str, Any] | None
    pod: dict[str, Any]
    # The per-env exec RBAC trio (D077), always present (unconditional, every env): a
    # ServiceAccount (CoreV1) + a Role + a RoleBinding granting the env `create pods/exec` on
    # its own pod, so the dev container's `cexec` can exec into a tool sidecar.
    service_account: dict[str, Any]
    role: dict[str, Any]
    role_binding: dict[str, Any]


def short_tunnel_name(env_id: str) -> str:
    """A VS Code tunnel name ≤20 chars (de-risk #3): ``kubecoder-<6hex suffix of env-id>``."""
    return f"kubecoder-{env_id.rsplit('-', 1)[-1]}"[:20]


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
            service_account=self._service_account(env_id),
            role=self._role(env_id),
            role_binding=self._role_binding(env_id),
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
            packages=manifest.packages,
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

    def _service(self, env_id: str, manifest: Manifest) -> dict[str, Any] | None:
        ports: list[dict[str, Any]] = [
            {"name": p.name, "port": p.port, "targetPort": p.port} for p in manifest.ports
        ]
        for name, expose in _normalized_services(manifest):
            for port in expose:
                ports.append({"name": f"{name}-{port}", "port": port, "targetPort": port})
        if not ports:
            return None  # nothing to expose → no Service (a port-less LoadBalancer is invalid)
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
        uid = self._config.storage.home_uid
        self._reject_reserved_tool_names(manifest, profile)
        init_containers = [
            self._service_sidecar(name) for name, _ in _normalized_services(manifest)
        ]
        init_containers += [self._tool_sidecar(tool) for tool in manifest.tools]
        init_containers.append(self._home_seed_init(profile))
        init_containers.append(_worker_app_init(self._config.images.worker))
        return {
            "apiVersion": "v1",
            "kind": "Pod",
            "metadata": self._meta(naming.pod_name(env_id), env_id),
            "spec": {
                "restartPolicy": "Always",
                "serviceAccountName": naming.env_sa_name(env_id),
                "securityContext": {"runAsUser": uid, "runAsGroup": uid, "fsGroup": uid},
                "affinity": self._affinity(),
                "tolerations": self._tolerations(),
                "initContainers": init_containers,
                "containers": [self._dev_container(env_id, manifest, profile)],
                "volumes": self._volumes(env_id, manifest),
            },
        }

    def _reject_reserved_tool_names(self, manifest: Manifest, profile: ProfileConfig) -> None:
        """A tool name must not collide with a controller-emitted container name (CT-04).

        The reserved set is *derived* from the names the composer actually emits: the profile's
        dev container name (read via ``.get("name")`` — ``main_container`` is an unvalidated dict
        per ``config.py``, and ``_dev_container`` never sets a name itself, so a name-less profile
        simply contributes no dev-name entry rather than raising ``KeyError``) plus the two init
        names. Tool-vs-tool / tool-vs-service collisions are already rejected at the slice-016
        contract layer, so service-sidecar names are deliberately NOT in this set."""
        reserved = {
            name
            for name in (profile.main_container.get("name"), HOME_SEED_NAME, WORKER_APP_NAME)
            if name
        }
        for tool in manifest.tools:
            if tool.name in reserved:
                raise ManifestInvalid(
                    f"tool name {tool.name!r} collides with a reserved container name"
                )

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
        home = self._config.storage.home_path
        env: list[dict[str, Any]] = [
            {"name": "HOME", "value": home},
            {
                # ``/opt/kubecoder-worker`` is prepended so ``cexec`` (a symlink to the worker
                # binary staged there by the worker-app init) resolves on PATH (D079).
                "name": "PATH",
                "value": (
                    f"/opt/kubecoder-worker:{home}/.local/bin:/usr/local/sbin:/usr/local/bin"
                    ":/usr/sbin:/usr/bin:/sbin:/bin"
                ),
            },
            # The env's own pod name (downward API), so the dev container's ``cexec`` knows which
            # pod to exec into (D077/D079).
            {"name": "POD_NAME", "valueFrom": {"fieldRef": {"fieldPath": "metadata.name"}}},
            {"name": "KUBECODER_ENV_JSON", "value": "/etc/kubecoder/env.json"},
            {"name": "KUBECODER_CONTROL_PORT", "value": str(CONTROL_PORT)},
            {"name": "KUBECODER_WORK_ROOT", "value": "/work"},
            {"name": "KUBECODER_STATUS_FILE", "value": "/work/.kubecoder/worker-status.json"},
            # The tunnel's per-pod working copy; it seeds from / writes back to the shared
            # home itself, so there is no separate KUBECODER_TUNNEL_AUTH_DIR any more (D061).
            {"name": "VSCODE_CLI_DATA_DIR", "value": f"{home}/{VSCODE_DATA_DIRNAME}"},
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
        home = self._config.storage.home_path
        mounts = [
            {"name": "worker-app", "mountPath": "/opt/kubecoder-worker"},
            {"name": "env-config", "mountPath": "/etc/kubecoder"},
            {"name": "work", "mountPath": "/work"},
            {"name": "home", "mountPath": home},
        ]
        # Per-pod overlays on top of the shared home. ``.local`` is the local-home ImageVolume
        # (see _volumes); the rest are emptyDirs (seeded from the image by the init, except
        # ``.vscode-cli-data``). None take a subPath.
        for dirname in (LOCAL_OVERLAY_DIRNAME, *HOME_OVERLAY_DIRS, VSCODE_DATA_DIRNAME):
            mounts.append({"name": _overlay_volume(dirname), "mountPath": f"{home}/{dirname}"})
        return mounts

    def _volumes(self, env_id: str, manifest: Manifest) -> list[dict[str, Any]]:
        host = self._config.storage.zfs_host_path
        env_root = f"{host}/{env_id}"
        volumes = [
            {"name": "worker-app", "emptyDir": {}},
            {"name": "env-config", "configMap": {"name": naming.env_config_map_name(env_id)}},
            _host_path("work", f"{env_root}/work"),
            # The single shared ZFS home, mounted at /home/<user> on every env pod (D061).
            _host_path("home", self._config.storage.home_host_path),
        ]
        # Each enabled service with a data path hostPath-mounts its env subfolder so the
        # service's data outlives a pod restart/stop-start (R9 layout; D029).
        for name, _ in _normalized_services(manifest):
            service = self._config.services[name]
            if service.data_path:
                volumes.append(_host_path(_svc_volume(name), f"{env_root}/{service.subfolder}"))
        # ``.local`` is a k8s ImageVolume mounting the local-home image's root (the kubelet
        # distributes it); only `reference` is set so the kubelet's default pull policy
        # (`Always` for `:latest`) applies, matching every other container here.
        volumes.append(
            {
                "name": _overlay_volume(LOCAL_OVERLAY_DIRNAME),
                "image": {"reference": self._config.images.local_home},
            }
        )
        for dirname in (*HOME_OVERLAY_DIRS, VSCODE_DATA_DIRNAME):
            volumes.append({"name": _overlay_volume(dirname), "emptyDir": {}})
        return volumes

    def _home_seed_init(self, profile: ProfileConfig) -> dict[str, Any]:
        """Seed the per-pod home overlays + the shell dotfiles from the **image's** home.

        Runs the dev image (so it sees the baked-in ``.cache``/``.npm``/``.npm-global``) but
        does **not** mount the shared home over ``/home/<user>`` — the shared home is mounted
        aside at ``/shared-home`` — so the image's originals aren't shadowed. Copies each
        overlay dir into its emptyDir and each dotfile into the shared home (D061). ``.local``
        is not seeded here: it's a k8s ImageVolume the kubelet mounts directly (see _volumes).
        Runs as the env uid so the copies are owned correctly."""
        home = self._config.storage.home_path
        overlays = " ".join(HOME_OVERLAY_DIRS)
        dotfiles = " ".join(HOME_DOTFILES)
        script = (
            "set -eu\n"
            f"for d in {overlays}; do\n"
            f'  if [ -d "{home}/$d" ]; then cp -a "{home}/$d/." "{_SEED_STAGE}/$d/"; fi\n'
            "done\n"
            f"for f in {dotfiles}; do\n"
            f'  if [ -f "{home}/$f" ]; then cp -a "{home}/$f" "{_SHARED_HOME_STAGE}/$f"; fi\n'
            "done\n"
        )
        mounts = [
            {"name": _overlay_volume(d), "mountPath": f"{_SEED_STAGE}/{d}"}
            for d in HOME_OVERLAY_DIRS
        ]
        mounts.append({"name": "home", "mountPath": _SHARED_HOME_STAGE})
        return {
            "name": HOME_SEED_NAME,
            "image": profile.main_container["image"],
            # Run as root so `cp -a` can preserve times/ownership onto the root-owned emptyDir
            # mountpoints (uid 1000 can't utime them → "Operation not permitted"). The copied
            # files keep the image's ownership (uid 1000), so the main container still owns them.
            "securityContext": {"runAsUser": 0},
            "command": ["sh", "-c", script],
            "volumeMounts": mounts,
        }

    def _service_sidecar(self, name: str) -> dict[str, Any]:
        service = self._config.services[name]
        container = dict(service.container)
        container.setdefault("name", name)
        container["restartPolicy"] = "Always"  # native sidecar
        # Persist the service's data on the env's ZFS subfolder (the volume is added by
        # ``_volumes``); appended after any volumeMounts the catalog spec already declares.
        if service.data_path:
            mounts = list(container.get("volumeMounts", []))
            mounts.append({"name": _svc_volume(name), "mountPath": service.data_path})
            container["volumeMounts"] = mounts
        return container

    def _tool_sidecar(self, tool: ManifestTool) -> dict[str, Any]:
        """A manifest-declared tool as a native sidecar (D078): an init container with
        ``restartPolicy: Always`` whose name is the tool name. It mounts only the shared
        ``work`` (/work) + ``home`` (home path) volumes — *none* of the dev container's home
        overlays, and not ``env-config``/``worker-app`` — and inherits the env uid/gid/fsGroup
        from the pod-level securityContext (no per-container ``runAsUser``). The keep-alive
        defaults (``command=["cat"]``, ``tty=True``) and the required ``resources.limits.memory``
        were already applied/enforced by the slice-016 contract model, so they pass through
        verbatim. ``workingDir``/``env`` are emitted only when present (omit-when-empty)."""
        home = self._config.storage.home_path
        container: dict[str, Any] = {
            "name": tool.name,
            "image": tool.image,
            "command": tool.command,
            "args": tool.args,
            "tty": tool.tty,
            "resources": tool.resources,
            "restartPolicy": "Always",  # native sidecar
            "volumeMounts": [
                {"name": "work", "mountPath": "/work"},
                {"name": "home", "mountPath": home},
            ],
        }
        if tool.working_dir is not None:
            container["workingDir"] = tool.working_dir
        if tool.env:
            container["env"] = [{"name": e.name, "value": e.value} for e in tool.env]
        return container

    # --- per-env exec RBAC (D077) ------------------------------------------------------

    def _service_account(self, env_id: str) -> dict[str, Any]:
        # Token left auto-mounted (no ``automountServiceAccountToken: false``) so the dev
        # container's ``cexec`` can read it (CT-06).
        return {
            "apiVersion": "v1",
            "kind": "ServiceAccount",
            "metadata": self._meta(naming.env_sa_name(env_id), env_id),
        }

    def _role(self, env_id: str) -> dict[str, Any]:
        # Exactly one rule: ``create pods/exec`` scoped via ``resourceNames`` to the env's own
        # pod (and no other rule). ``resourceNames`` restricts the subresource because the pod
        # name is in the request URL (D077).
        return {
            "apiVersion": "rbac.authorization.k8s.io/v1",
            "kind": "Role",
            "metadata": self._meta(naming.env_role_name(env_id), env_id),
            "rules": [
                {
                    "apiGroups": [""],
                    "resources": ["pods/exec"],
                    "verbs": ["create"],
                    "resourceNames": [naming.pod_name(env_id)],
                }
            ],
        }

    def _role_binding(self, env_id: str) -> dict[str, Any]:
        return {
            "apiVersion": "rbac.authorization.k8s.io/v1",
            "kind": "RoleBinding",
            "metadata": self._meta(naming.env_role_binding_name(env_id), env_id),
            "subjects": [
                {
                    "kind": "ServiceAccount",
                    "name": naming.env_sa_name(env_id),
                    "namespace": self._namespace,
                }
            ],
            "roleRef": {
                "apiGroup": "rbac.authorization.k8s.io",
                "kind": "Role",
                "name": naming.env_role_name(env_id),
            },
        }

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


def _overlay_volume(dirname: str) -> str:
    """A k8s-safe volume name for a home overlay dir (``.npm-global`` → ``home-npm-global``)."""
    return f"home-{dirname.lstrip('.')}"


def _svc_volume(name: str) -> str:
    """The hostPath volume name for a service's persistent data subfolder (``svc-postgres``)."""
    return f"svc-{name}"


def _host_path(name: str, path: str) -> dict[str, Any]:
    return {"name": name, "hostPath": {"path": path, "type": "DirectoryOrCreate"}}


def _worker_app_init(worker_image: str) -> dict[str, Any]:
    # Copy the single static worker binary into the shared emptyDir (D068) and stage a relative
    # ``cexec`` symlink beside it (D079) so the dev container resolves ``cexec`` -> ``worker`` on
    # PATH (argv[0]-basename dispatch is slice 018's concern). Runs as root so cp -a preserves the
    # binary's 0755 exec bit; the main container then execs /opt/kubecoder-worker/worker.
    return {
        "name": WORKER_APP_NAME,
        "image": worker_image,
        "securityContext": {"runAsUser": 0},
        "command": [
            "sh",
            "-c",
            "cp -a /opt/kubecoder-worker/worker /dst/worker && ln -s worker /dst/cexec",
        ],
        "volumeMounts": [{"name": "worker-app", "mountPath": "/dst"}],
    }
