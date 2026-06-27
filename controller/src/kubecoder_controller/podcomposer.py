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

The env home is split into **three storage tiers** mounted over a single shared ZFS folder at
``/home/<user>`` on every env pod (D061/D096):

- **Shared** — the shared ZFS home itself (``<zfs>/system/home``), one folder for all envs.
  It holds the shared claude.ai credential, ``~/.claude``, ``~/.claude.json`` (incl. the
  operator's MCP config), the git identity/credentials (``~/.gitconfig`` / ``~/.git-credentials``
  stay shared across envs by deliberate operator choice), and ``.vscode-cli-shared``. Anything
  not overlaid by one of the other two tiers resolves here. The four shell dotfiles are copied
  from the image into the shared home at start (k8s can't mount-overlay a single file).
- **Per-pod ephemeral** (``emptyDir``) — ``.npm-global`` (image-seeded by the home-seed init so
  an image bump takes effect, not shadowed by the shared home) and ``.vscode-cli-data`` (the VS
  Code tunnel's working copy — a fresh-per-pod overlay because the tunnel doesn't tolerate
  concurrent writers). ``.local`` is a Kubernetes **ImageVolume** mounting the local-home
  image's root directly at ``$HOME/.local`` (no ``subPath``) — the kubelet distributes
  ``.local`` (where ``.local/bin/claude`` lives) instead of the home-seed init.
- **Per-env persistent** (``hostPath`` under ``<env-id>/home/<dir>``) — a controller system list
  (``.cache``/``.npm``/``.vscode-cli-servers``/``.vscode-server``/``.vscode-remote-containers``)
  unioned-and-deduplicated with the manifest's ``home_overlays`` (see ``persistent_overlay_dirs``).
  Each is backed by durable per-env host storage (like ``work/`` and the sidecar subfolders),
  mounted at ``$HOME/<dir>``, **starts empty** (never image-seeded — slice 036 already un-baked
  ``.cache``/``.npm`` from the dev image), and survives a pod restart / stop→start.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

from kubecoder_contracts import (
    GithubLevel,
    Manifest,
    ManifestTool,
    PortType,
    ServiceSelector,
    WorkerCodeTunnel,
    WorkerEnvConfig,
    WorkerGithub,
    WorkerPreamble,
)

from . import naming
from .config import ControllerConfig, ProfileConfig
from .constants import env_labels, front_service_labels
from .manifest_reader import ManifestInvalid

CONTROL_PORT = 44555  # the worker's in-pod control API; high/reserved so it never collides
# with a catalog service (e.g. MinIO's 9000) or an app port in the shared pod network namespace.
WORKER_ENTRYPOINT = "/opt/kubecoder-worker/worker"
GITHUB_CATALOG_KEY = {GithubLevel.rw: "github-rw"}

# Per-pod emptyDir overlays seeded from the image's home at start, so an image/Claude bump
# actually takes effect instead of being shadowed by the shared home (D061). ``.local`` is
# NOT here — it's a Kubernetes ImageVolume mounting the local-home image's root (see
# LOCAL_OVERLAY_DIRNAME / _volumes), not an emptyDir, and is not seeded. ``.cache``/``.npm``
# moved to the per-env persistent tier (SYSTEM_PERSISTENT_OVERLAY_DIRS, D096), so only the
# image-owned ``.npm-global`` remains a seeded per-pod emptyDir here.
HOME_OVERLAY_DIRS = (".npm-global",)
# The controller's built-in per-env persistent overlay dirs (D096): each is hostPath-backed
# under ``<env-id>/home/<dir>`` (not an emptyDir, not the shared home), starts empty, and
# survives a pod restart. Unioned-and-deduplicated with the manifest's ``home_overlays`` by
# ``persistent_overlay_dirs``. ``.cache``/``.npm`` live here (their caches are worth keeping
# per env); the VS Code server trees keep a tunnel/remote session's installed servers per env.
SYSTEM_PERSISTENT_OVERLAY_DIRS = (
    ".cache",
    ".npm",
    ".vscode-cli-servers",
    ".vscode-server",
    ".vscode-remote-containers",
)
# The per-env folder level under which each catalog service's persistent data subfolder lives
# (``<env-id>/sidecars/<subfolder>``); applied identically by the composer hostPath and storage.
SIDECARS_SUBDIR = "sidecars"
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

# Controller-internal pod annotation (NOT a wire contract): the comma-joined names of the
# manifest tool sidecars composed into this pod (slice 023, D6). The restart fingerprint reads
# it from both the running pod and the composed candidate to tell tool sidecars apart from
# catalog-service sidecars (both are non-fixed init containers). Omitted when there are no tools.
TOOL_SIDECARS_ANNOTATION = "kubecoder.local/tool-sidecars"

# Kubeconfig file-projection (D085): each catalog key is projected as its own Secret volume
# (selecting exactly that key) + a subPath dev-container volumeMount that lands it as a FILE
# at the target path under ``~/.kube`` — by reference from the ESO catalog (D031), never
# copied. The base ``config`` is projected for EVERY env; the two write files are gated on the
# effective grant. Fixed key→path constants (not driven by the secret_catalog list).
KUBECONFIG_BASE_KEY = "kubeconfig"
KUBECONFIG_DEV_WRITE_KEY = "kubeconfig-dev-write"
KUBECONFIG_PRD_WRITE_KEY = "kubeconfig-prd-write"
KUBECONFIG_BASE_FILE = "config"
KUBECONFIG_DEV_WRITE_FILE = "config-dev-write"
KUBECONFIG_PRD_WRITE_FILE = "config-prd-write"


@dataclass(frozen=True)
class _KubeconfigProjection:
    """One kubeconfig file to project: which catalog key, the in-pod absolute file path, the
    filename component the subPath selects, and the pod volume name."""

    catalog_key: str
    abs_path: str
    basename: str
    volume_name: str


@dataclass(frozen=True)
class ComposedEnv:
    config_map: dict[str, Any]
    secret: dict[str, Any]
    # None when the env exposes no ports — a LoadBalancer Service with no ``spec.ports`` is
    # invalid, and a port-less env (e.g. a bare claude-dev env reached only via the tunnel)
    # has nothing to front. A later manifest that adds ports gets a Service on the next bring-up.
    service: dict[str, Any] | None
    # One ClusterIP "front" Service per offloaded app port (D086, slice 026), carrying the nginx
    # edge-offload annotations so the home nginx terminates TLS for ``<port-name>.<env-id>.home``.
    # Empty when no port opts into ``sslOffload``. Reconciled as a set, never restart-worthy, and
    # independent of the main LB Service above.
    front_services: list[dict[str, Any]]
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


# A DNS-1123 *label*: lowercase alphanumerics and ``-``, starting and ending alphanumeric. The
# derived overlay volume name (``home-<dir>``) must satisfy this (it becomes a k8s object name).
_DNS1123_LABEL = re.compile(r"^[a-z0-9]([-a-z0-9]*[a-z0-9])?$")


def persistent_overlay_dirs(manifest: Manifest) -> list[str]:
    """The env's per-env persistent overlay dirs (D096): the controller system list followed by
    each ``manifest.home_overlays`` entry not already present — deduplicated across the system
    list AND repeats within the manifest, preserving order (system first, then new manifest
    entries in declaration order). This single helper is the source of truth for BOTH the pod
    volumes/mounts (``_volumes`` / ``_dev_mounts``) AND the host ``home/<dir>`` mkdir+chown
    (``storage.ensure_env``), so the dirs the pod mounts always equal the dirs storage provisions.
    """
    dirs = list(SYSTEM_PERSISTENT_OVERLAY_DIRS)
    seen = set(dirs)
    for overlay in manifest.home_overlays:
        if overlay not in seen:
            dirs.append(overlay)
            seen.add(overlay)
    return dirs


# Every controller built-in home-overlay dir whose derived volume name a manifest entry may not
# collide with: the local-home ImageVolume, the per-pod ephemeral emptyDirs, AND the system
# persistent list. A duplicate volume name is an invalid pod — EXCEPT a verbatim system-list
# entry, which is a legitimate dedup (handled in validate_home_overlays).
_RESERVED_OVERLAY_DIRS = (
    LOCAL_OVERLAY_DIRNAME,
    *HOME_OVERLAY_DIRS,
    VSCODE_DATA_DIRNAME,
    *SYSTEM_PERSISTENT_OVERLAY_DIRS,
)


def validate_home_overlays(manifest: Manifest) -> None:
    """Reject a contract-valid ``home_overlays`` entry the controller can't realize (D096).

    A pure, free-standing validator (not a composer method) so it can run both inside ``_pod``
    (the sync path composes a candidate but never provisions) AND from ``_bring_up`` *before*
    ``storage.ensure_env`` mkdir's anything (the create path, so a rejected create leaves no
    stray ``home/<bad>`` dir on disk). Calling it twice on the create path is harmless. Raises
    :class:`ManifestInvalid`, surfacing as sync ``422`` / create ``environment.error`` like the
    other admission guards. The contract layer already rejected blank/``/``/``.``/``..``/absolute
    entries, so each entry here is a single non-empty component.

    The collision checks are all on the **derived** volume name ``_overlay_volume(entry)`` (=
    ``home-<entry.lstrip('.')>``), because that — not the authored string — is what becomes a
    k8s volume name and what a duplicate makes an invalid pod. Two entries with different dotting
    (e.g. ``cache`` vs ``.cache``, or ``npm-global`` vs ``.npm-global``) derive the SAME volume
    name and so cannot coexist. Three rejections, each naming the offending entry + derived name:

    - **(Q2) DNS-1123-unsafe derived name** — ``vol`` is not a valid DNS-1123 label. The ``≤63``
      bound is on the **derived** ``vol`` (the ``home-`` prefix adds 5 chars), not the raw entry.
      Reachable rejects (each passes the contract, fails here): ``.Foo`` (uppercase), ``...``
      (all-dots → ``home-`` ends in ``-``), ``.foo_bar`` (underscore), ``x-`` (trailing dash),
      and an over-length name.
    - **(Q1) built-in-tier collision** — ``vol`` is a name a controller built-in already occupies
      (the ImageVolume ``.local``, a per-pod ephemeral, or a system persistent-list dir). The lone
      exception: an entry that is **verbatim** a system-list member is a legitimate dedup (CT-01),
      allowed and deduplicated by :func:`persistent_overlay_dirs`. So ``.cache`` is fine but
      ``cache``/``.npm-global``/``local`` are rejected.
    - **manifest-internal duplicate** — ``vol`` was already produced by an earlier manifest entry
      (e.g. ``.gradle`` + ``gradle`` both derive ``home-gradle``).

    Ordinary names (``.gradle``/``.m2``/``.cargo``/``.nuget``) pass.
    """
    system_verbatim = frozenset(SYSTEM_PERSISTENT_OVERLAY_DIRS)
    reserved_volumes = frozenset(_overlay_volume(d) for d in _RESERVED_OVERLAY_DIRS)
    seen: dict[str, str] = {}  # derived vol -> the earlier manifest entry that produced it
    for overlay in manifest.home_overlays:
        vol = _overlay_volume(overlay)
        if not (len(vol) <= 63 and _DNS1123_LABEL.match(vol)):
            raise ManifestInvalid(
                f"home overlay {overlay!r} derives an invalid Kubernetes volume name {vol!r} "
                "(must be a DNS-1123 label: lowercase alphanumerics and '-', ≤63 chars)"
            )
        if overlay in system_verbatim:
            continue  # a legitimate dedup of a built-in persistent dir (CT-01)
        if vol in reserved_volumes:
            raise ManifestInvalid(
                f"home overlay {overlay!r} derives the volume name {vol!r}, which collides with a "
                "built-in home tier (a per-pod ephemeral, the local-home ImageVolume, or a system "
                "persistent overlay) — not per-env persistent"
            )
        if vol in seen:
            raise ManifestInvalid(
                f"home overlay {overlay!r} derives the volume name {vol!r}, already derived by "
                f"home overlay {seen[vol]!r} — two entries cannot map to one volume"
            )
        seen[vol] = overlay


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
            front_services=self._front_services(env_id, manifest),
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
        # Present-flags carry exactly the effective grants used to gate the write-file
        # projection, so the worker never lists a kubeconfig the pod did not mount (D085).
        effective_dev, effective_prd = self._effective_grants(manifest)
        return WorkerEnvConfig(
            env_id=env_id,
            cwd=manifest.cwd,
            github=WorkerGithub(level=manifest.capabilities.github),
            code_tunnel=tunnel,
            preamble=WorkerPreamble(facts=manifest.preamble.facts),
            packages=manifest.packages,
            setup=manifest.setup,
            kube_dev_write=effective_dev,
            kube_prd_write=effective_prd,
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
        ports: list[dict[str, Any]] = []
        for p in manifest.ports:
            ports.extend(_service_port_entries(p.name, p.port, p.type))
        for name, expose in _normalized_services(manifest):
            service_cfg = self._config.services[name]
            port_types = {sp.port: sp.type for sp in service_cfg.ports}
            for port in expose:
                port_type = port_types.get(port, PortType.tcp)
                ports.extend(_service_port_entries(f"{name}-{port}", port, port_type))
        _reject_colliding_service_ports(ports)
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
                # Preserve the client source IP for env services (so the worker sees the real
                # caller); the LB IP is per-env so no cross-node hop is lost.
                "externalTrafficPolicy": "Local",
                "selector": env_labels(env_id),
                "ports": ports,
            },
        }

    # --- per-port HTTPS edge-offload front Services (D086, slice 026) -------------------

    def _front_services(self, env_id: str, manifest: Manifest) -> list[dict[str, Any]]:
        """One ClusterIP front Service per offloaded port (``sslOffload: true``, necessarily
        ``type: http`` — the manifest already rejects offload on any other type, so the loop
        naturally skips non-http ports). Each carries exactly three nginx annotations (no
        ``is-public`` — the absent flag means intranet-only step-ca, D086; no
        ``dns.webathome.org/hostname`` — DNS is automatic from ``server-name``), selects the env
        pod (same selector as the main Service), and exposes the port as a plain-HTTP TCP
        upstream. The object name + the ``server-name`` host both derive from ``naming`` so the
        cert/routing host and the read-model URL cannot drift (C2). Empty when no port is
        offloaded."""
        return [
            {
                "apiVersion": "v1",
                "kind": "Service",
                "metadata": {
                    "name": naming.front_service_name(env_id, p.name),
                    "namespace": self._namespace,
                    "labels": front_service_labels(env_id, p.name),
                    "annotations": {
                        "nginx.webathome.org/server-name": naming.offload_host(env_id, p.name),
                        "nginx.webathome.org/enable-ssl": "yes",
                        "nginx.webathome.org/target-port": str(p.port),
                    },
                },
                "spec": {
                    "type": "ClusterIP",
                    "selector": env_labels(env_id),
                    "ports": [
                        {
                            "name": "http",
                            "port": p.port,
                            "targetPort": p.port,
                            "protocol": "TCP",
                        }
                    ],
                },
            }
            for p in manifest.ports
            if p.ssl_offload
        ]

    # --- the env Pod -------------------------------------------------------------------

    def _pod(self, env_id: str, manifest: Manifest, profile: ProfileConfig) -> dict[str, Any]:
        uid = self._config.storage.home_uid
        self._reject_reserved_tool_names(manifest, profile)
        # Reject an unrealizable home_overlays entry at the compose seam so the SYNC path (which
        # composes a candidate but never calls ensure_env) surfaces it as a 422 (D096). The CREATE
        # path also calls this earlier in _bring_up, before provisioning — calling the pure
        # validator twice is harmless.
        validate_home_overlays(manifest)
        init_containers = [
            self._service_sidecar(name) for name, _ in _normalized_services(manifest)
        ]
        init_containers += [self._tool_sidecar(tool) for tool in manifest.tools]
        init_containers.append(self._home_seed_init(profile))
        init_containers.append(_worker_app_init(self._config.images.worker))
        meta = self._meta(naming.pod_name(env_id), env_id)
        if manifest.tools:
            # Self-identify the tool sidecars so the restart fingerprint can tell them apart
            # from catalog-service sidecars (both are non-fixed init containers — D6). Omitted
            # entirely when there are no tools (never an empty string).
            meta["annotations"] = {
                TOOL_SIDECARS_ANNOTATION: ",".join(tool.name for tool in manifest.tools)
            }
        return {
            "apiVersion": "v1",
            "kind": "Pod",
            "metadata": meta,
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
        container["args"] = [WORKER_ENTRYPOINT, "serve"]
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
        container["volumeMounts"] = self._dev_mounts(manifest)
        return container

    def _dev_env(self, env_id: str, manifest: Manifest) -> list[dict[str, Any]]:
        home = self._config.storage.home_path
        env: list[dict[str, Any]] = [
            {"name": "HOME", "value": home},
            # The dev image no longer bakes a timezone; the controller projects the configured
            # one so the env pod keeps correct local time (verbatim pass-through).
            {"name": "TZ", "value": self._config.timezone},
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
            {"name": "KUBE_CODER_ENVIRONMENT_ID", "value": env_id},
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

    def _dev_mounts(self, manifest: Manifest) -> list[dict[str, Any]]:
        home = self._config.storage.home_path
        mounts = [
            {"name": "worker-app", "mountPath": "/opt/kubecoder-worker"},
            {"name": "env-config", "mountPath": "/etc/kubecoder"},
            {"name": "work", "mountPath": "/work"},
            {"name": "home", "mountPath": home},
        ]
        # Per-pod overlays on top of the shared home. ``.local`` is the local-home ImageVolume
        # (see _volumes); the rest are emptyDirs (``.npm-global`` seeded from the image by the
        # init, ``.vscode-cli-data`` not). None take a subPath.
        for dirname in (LOCAL_OVERLAY_DIRNAME, *HOME_OVERLAY_DIRS, VSCODE_DATA_DIRNAME):
            mounts.append({"name": _overlay_volume(dirname), "mountPath": f"{home}/{dirname}"})
        # Per-env persistent overlays (hostPath, see _volumes), mounted at $HOME/<dir> over the
        # shared home. The volume name matches _volumes (single source of truth, D096).
        for dirname in persistent_overlay_dirs(manifest):
            mounts.append({"name": _overlay_volume(dirname), "mountPath": f"{home}/{dirname}"})
        # Each kubeconfig is a read-only subPath mount landing its single Secret item as a file
        # at the exact ``~/.kube`` path (overlaying per-pod over the shared home, never persisted
        # into it). Same projection list as _volumes, so a mount never lacks its volume (D085).
        for proj in self._kubeconfig_projections(manifest):
            mounts.append(
                {
                    "name": proj.volume_name,
                    "mountPath": proj.abs_path,
                    "subPath": proj.basename,
                    "readOnly": True,
                }
            )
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
        # service's data outlives a pod restart/stop-start (R9 layout; D029). The host-side
        # subfolder lives under the ``sidecars/`` level (D096); the in-container mount path
        # (``service.data_path``, set in _service_sidecar) is unchanged.
        for name, _ in _normalized_services(manifest):
            service = self._config.services[name]
            if service.data_path:
                volumes.append(
                    _host_path(
                        _svc_volume(name),
                        f"{env_root}/{SIDECARS_SUBDIR}/{service.subfolder}",
                    )
                )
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
        # Per-env persistent overlays: a durable hostPath under ``<env-id>/home/<dir>`` (not an
        # emptyDir, not the shared home), so caches/server trees survive a pod restart (D096).
        # Same list ``storage.ensure_env`` provisions + chowns, so the dirs match (single source).
        for dirname in persistent_overlay_dirs(manifest):
            volumes.append(
                _host_path(_overlay_volume(dirname), f"{env_root}/home/{dirname}")
            )
        # Per-file kubeconfig Secret volumes, each selecting exactly its catalog key from the
        # ESO catalog Secret (NOT optional → a missing key fails the pod loud, D-A2/D031). Same
        # projection list as _dev_mounts, so a volume never lacks its subPath mount (D085).
        for proj in self._kubeconfig_projections(manifest):
            volumes.append(
                {
                    "name": proj.volume_name,
                    "secret": {
                        "secretName": self._catalog_secret_name,
                        "items": [{"key": proj.catalog_key, "path": proj.basename}],
                    },
                }
            )
        return volumes

    def _home_seed_init(self, profile: ProfileConfig) -> dict[str, Any]:
        """Seed the per-pod home overlays + the shell dotfiles from the **image's** home.

        Runs the dev image (so it sees the baked-in ``.npm-global``) but does **not** mount the
        shared home over ``/home/<user>`` — the shared home is mounted aside at ``/shared-home``
        — so the image's originals aren't shadowed. Copies each per-pod overlay dir
        (``HOME_OVERLAY_DIRS`` = ``.npm-global``) into its emptyDir and each dotfile into the
        shared home (D061). ``.cache``/``.npm`` are NOT seeded here — they moved to the per-env
        persistent tier, which starts empty (D096). ``.local`` is not seeded either: it's a k8s
        ImageVolume the kubelet mounts directly (see _volumes). Runs as root so the copies land
        on the root-owned emptyDir mountpoints (the copied files keep the image's uid)."""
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

    def _effective_grants(self, manifest: Manifest) -> tuple[bool, bool]:
        """The effective (dev, prd) write grants (D085): the manifest's tri-state capability
        when set (explicit True OR False), else the controller global default. Resolved once
        and reused for both the write-file projection and the worker present-flags so the two
        can never disagree."""
        cap = manifest.capabilities
        access = self._config.kube_access
        effective_dev = cap.kube_dev_write if cap.kube_dev_write is not None else access.dev_write
        effective_prd = cap.kube_prd_write if cap.kube_prd_write is not None else access.prd_write
        return effective_dev, effective_prd

    def _kubeconfig_projections(self, manifest: Manifest) -> list[_KubeconfigProjection]:
        """The kubeconfig files to project for this env: the base ``config`` always, plus a
        write file per effective grant. _volumes and _dev_mounts iterate THIS one list so a
        volume always has its matching subPath mount and vice-versa (D085)."""
        home = self._config.storage.home_path
        projections = [
            _KubeconfigProjection(
                catalog_key=KUBECONFIG_BASE_KEY,
                abs_path=f"{home}/.kube/{KUBECONFIG_BASE_FILE}",
                basename=KUBECONFIG_BASE_FILE,
                volume_name=KUBECONFIG_BASE_KEY,
            )
        ]
        effective_dev, effective_prd = self._effective_grants(manifest)
        if effective_dev:
            projections.append(
                _KubeconfigProjection(
                    catalog_key=KUBECONFIG_DEV_WRITE_KEY,
                    abs_path=f"{home}/.kube/{KUBECONFIG_DEV_WRITE_FILE}",
                    basename=KUBECONFIG_DEV_WRITE_FILE,
                    volume_name=KUBECONFIG_DEV_WRITE_KEY,
                )
            )
        if effective_prd:
            projections.append(
                _KubeconfigProjection(
                    catalog_key=KUBECONFIG_PRD_WRITE_KEY,
                    abs_path=f"{home}/.kube/{KUBECONFIG_PRD_WRITE_FILE}",
                    basename=KUBECONFIG_PRD_WRITE_FILE,
                    volume_name=KUBECONFIG_PRD_WRITE_KEY,
                )
            )
        return projections

    def _meta(self, name: str, env_id: str) -> dict[str, Any]:
        return {"name": name, "namespace": self._namespace, "labels": env_labels(env_id)}

    def _secret_ref(self, env_var: str, secret_name: str, key: str) -> dict[str, Any]:
        return {"name": env_var, "valueFrom": {"secretKeyRef": {"name": secret_name, "key": key}}}

    def _catalog_ref(self, env_var: str, key: str) -> dict[str, Any]:
        return {
            "name": env_var,
            "valueFrom": {"secretKeyRef": {"name": self._catalog_secret_name, "key": key}},
        }


def _service_port_entries(
    base_name: str, port: int, port_type: PortType
) -> list[dict[str, Any]]:
    """Map one logical port to its k8s Service ``spec.ports`` entries by L4 protocol (D-A4,
    Service-only): http/https/tcp → one TCP entry; udp → one UDP entry; tcp/udp → two entries
    on the same port number named ``<base>-tcp`` / ``<base>-udp`` (k8s requires unique names
    when >1). Single-protocol ports keep their plain name and carry an explicit ``protocol``."""
    if port_type == PortType.udp:
        return [{"name": base_name, "port": port, "targetPort": port, "protocol": "UDP"}]
    if port_type == PortType.tcp_udp:
        return [
            {"name": f"{base_name}-tcp", "port": port, "targetPort": port, "protocol": "TCP"},
            {"name": f"{base_name}-udp", "port": port, "targetPort": port, "protocol": "UDP"},
        ]
    return [{"name": base_name, "port": port, "targetPort": port, "protocol": "TCP"}]


def _reject_colliding_service_ports(ports: list[dict[str, Any]]) -> None:
    """A LoadBalancer Service rejects a duplicate ``spec.ports[].name`` at apply (CT-01/CT-02).

    The manifest schema (``Manifest._validate_port_names``) only dedups the *raw* port names; it
    can't see the ``-tcp``/``-udp`` split entries the composer derives for a ``tcp/udp`` port nor
    the ``<service>-<port>`` service-port names. So an app port literally named ``minio-9000-tcp``
    plus an opted-in ``tcp/udp`` service port ``minio:9000`` (split into ``minio-9000-tcp`` /
    ``minio-9000-udp``) emits two ``spec.ports[]`` named ``minio-9000-tcp`` — a collision invisible
    to the schema, rejected only by the API server.

    Run a uniform dedup over the **exact** emitted entry list (the set ``_service`` itself built),
    so the check can never drift from what is applied, and raise the existing ``ManifestInvalid``
    on the first duplicate (first-collision-wins, mirroring ``_reject_reserved_tool_names``)."""
    seen: set[str] = set()
    for entry in ports:
        name = entry["name"]
        if name in seen:
            raise ManifestInvalid(
                f"service port name {name!r} collides with another emitted Service port "
                "(check the tcp/udp split entries and the <service>-<port> service-port names)"
            )
        seen.add(name)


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
