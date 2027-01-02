"""PodComposer — compose the per-env Kubernetes objects (R7).

Maps (env-id, repo, manifest, profile, control token) + controller config to the four
objects the controller applies for an environment:

- the **env ConfigMap** (the worker's mounted ``env.json`` = :class:`WorkerEnvConfig`),
- the **per-env control Secret** (the env's two tokens and the key of its secret checksums;
  catalog secrets are projected by reference, never copied — D031),
- the **env-tier LoadBalancer Service** (app ports + opted-in service ports; holds the
  env's DNS name + LB IP),
- the **env Pod**.

**This module reads the cluster in exactly one place**: :meth:`PodComposer.catalog_names` resolves
the admissible secret names from the LIVE catalog Secret (:class:`SecretCatalog`, one
``get_secret`` per resolution), and raises :class:`CatalogUnavailable` when that Secret cannot be
read or omits a key the deployment declares (:func:`required_catalog_keys`). The bring-up and
restart seams call it once per
attempt and hand the set to :meth:`compose`, which performs no I/O itself — so one resolution
decides both the service data directories the create path provisions before composing and the
services composition keeps. That read belongs to those two paths alone: an environment's
PROJECTION is assembled from stored metadata plus the live cache (``store.EnvironmentBuilder``,
which holds no k8s client), and moving a catalog resolution onto that path would make every env
card depend on the catalog being readable.

The Pod mirrors the validated ``hack/phase2-worker-testpod/04-pod.yaml`` template, adapted
for the controller model:

- **no ``seed-repo`` init container** — the controller clones the repos onto ZFS itself
  (D045); the worker no longer clones.
- **the worker binary is delivered as a read-only ImageVolume** mounting the worker ship image's
  root at ``/opt/kubecoder/bin`` (D121, mirroring the local-home ``.local`` ImageVolume below) — no
  init container stages it. That root carries ``worker`` (the daemon — the dev container launches
  it by invoking the binary as ``worker``, no ``serve`` argument), ``cexec`` (D079 — the symlink is
  baked into the image now, not staged by an init) and ``kc`` (the in-pod user CLI symlink); the
  dev container's PATH leads with ``/opt/kubecoder/bin`` so all three resolve. A **second
  ImageVolume** carries the packaged VS Code extension at ``/opt/kubecoder/share/extension.vsix``
  (D095 — an image file referenced read-only, not Go-embedded), on the dev container alone.
- **hostPath**, not a PVC — env pods mount subdirs of ``<zfsHostPath>/<slug>/envs/<hash>``
  directly (D050/R9/D122), so they are not auto-pinned by a PVC; placement is stamped explicitly.
  A repo marked ``shared`` is cloned once per project at ``<zfsHostPath>/<slug>/repos/<repo-slug>``
  and hostPath-overmounted at ``/work/<path>`` over the per-env work volume in every container that
  mounts ``/work``, so every env of the project shares one working tree (D122) and the path resolves
  the same checkout in a ``cexec`` session and over the Samba share.
- **``secretKeyRef``** for ``GH_TOKEN`` (catalog ``github-rw`` by level) and
  the manifest's named secrets — projected by reference from the catalog Secret (D031).
- **placement** (nodeAffinity storage+performance, or the controller's own node where the
  deployment configures no labels, + the performance toleration) and
  **``runAsUser``** = the configured home uid (D050/D056/D061) stamped on.

The env home is split into **three storage tiers** mounted over a single shared ZFS folder at
``/home/<user>`` on every env pod (D061/D096):

- **Shared** — the shared ZFS home itself (``<zfs>/system/home``), one folder for all envs.
  It holds the shared claude.ai credential, ``~/.claude``, ``~/.claude.json`` (incl. the
  operator's MCP config), the git identity/credentials (``~/.gitconfig`` / ``~/.git-credentials``
  stay shared across envs by deliberate operator choice), and ``.vscode-cli-shared``. Anything
  not overlaid by one of the other two tiers resolves here. The three shell dotfiles are copied
  from the image into the shared home at start (k8s can't mount-overlay a single file).
- **Per-pod** — ``.local`` is a Kubernetes **ImageVolume** mounting the local-home image's root
  directly at ``$HOME/.local`` (no ``subPath``) — the kubelet distributes ``.local`` (where
  ``.local/bin/claude`` lives) instead of the home-seed init. ``.kube`` is a plain ``emptyDir``
  (``HOME_OVERLAY_DIRS``) that the per-file kubeconfig ``subPath`` mounts land inside, so the
  dir's file set equals the granted set on every start. Neither is ever image-seeded (D116).
- **Per-env persistent** (``hostPath`` under ``<env-id>/home/<dir>``) — a controller system list
  (``.vscode-cli-servers``/``.vscode-server``/``.vscode-remote-containers``/
  ``.vscode-cli-data``) unioned-and-deduplicated with the profile's ``home_overlays``, the
  manifest's ``home_overlays`` AND every selected toolchain's ``home_overlays``
  (see ``persistent_overlay_dirs``). Each is backed
  by durable per-env host storage (like ``work/`` and the sidecar subfolders), mounted at
  ``$HOME/<dir>``, **starts empty** (never image-seeded), and survives a pod
  restart / stop→start. ``.vscode-cli-data`` holds
  the VS Code CLI's tunnel-state file ``code_tunnel.json`` (``VSCODE_CLI_DATA_DIR``); persisting the
  dir per-env means the tunnel identity survives the pod, and — rooted at the per-env ``env_root`` —
  it stays distinct per env, so two concurrent envs keep distinct tunnel ids (D088).
"""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from functools import partial
from typing import Any

from kubecoder_contracts import (
    HTTPS_PORTS,
    GithubLevel,
    InstructionSection,
    Manifest,
    ManifestCapabilities,
    ManifestTool,
    PortType,
    ServiceSelector,
    ToolchainSelector,
    WorkerCodeTunnel,
    WorkerEnvConfig,
    WorkerGithub,
    WorkerHttpsPort,
    WorkerKubeconfig,
    WorkerPreamble,
    WorkerService,
    WorkerSshd,
    port_type_l4_protocols,
)

from . import layout, naming
from .config import (
    DNS1123_LABEL,
    FLEET_ADAPTER_SECRET_KEY,
    FLEET_ADAPTER_URL_ENV,
    ControllerConfig,
    FleetAdapter,
    ImageBuilderConfig,
    ProfileConfig,
    ServiceConfig,
    ToolchainConfig,
    container_memory_limit,
    profile_memory_limit,
)
from .constants import (
    CATALOG_IMAGE_VOLUMES_ANNOTATION,
    CATALOG_IMAGES_ANNOTATION,
    DEPLOYMENT_ID_ANNOTATION,
    OVERFLOW_LEASE_ANNOTATION,
    SHARED_REPO_VOLUME_PREFIX,
    env_labels,
    front_service_labels,
)
from .env_shape import (
    application_ports,
    normalized_services,
    normalized_tools,
    reached_at,
    service_exposed_ports,
)
from .errors import unknown_node_problem
from .gitclient import repo_slug
from .image_digests import PinnedImage
from .k8s import K8sClient
from .manifest_reader import ManifestInvalid, is_primary_checkout_dir, repo_dir_name
from .own_address import OwnAddress

CONTROL_PORT = 44555  # the worker's in-pod control API; high/reserved so it never collides
# with a catalog service (e.g. MinIO's 9000) or an app port in the shared pod network namespace.
# The worker is delivered as a read-only k8s ImageVolume whose image root IS the binaries directory
# — ``worker``, ``cexec`` (D079 — the symlink is baked into the image, not init-staged) and ``kc`` —
# mounted at WORKER_BIN_DIR (D121, mirroring the local-home ImageVolume). The packaged VS Code
# extension is a SECOND ImageVolume carrying ``extension.vsix`` at its own root, mounted at
# VSIX_MOUNT_PATH so the worker finds it as its executable's sibling ``../share/extension.vsix``
# (D095 — an image file referenced read-only, not Go-embedded). Each image root must land whole at
# the path its contents belong at, because this cluster silently ignores ``subPath`` on an
# ImageVolume (root ``docs/platform/cluster-quirks.md``); WORKER_MOUNT_ROOT itself is therefore not
# a mount but an ordinary dev-container directory holding the two as siblings. args[0], the PATH
# lead and both mount paths derive from WORKER_MOUNT_ROOT so they cannot drift.
WORKER_VOLUME_NAME = "worker"
WORKER_MOUNT_ROOT = "/opt/kubecoder"
WORKER_BIN_DIR = f"{WORKER_MOUNT_ROOT}/bin"
WORKER_BINARY = f"{WORKER_BIN_DIR}/worker"
# The image builder's client is the one dispatch symlink that does NOT sit at the ship image's root:
# that image is built by kaniko, which drops any entry whose last path component is ``kaniko`` and
# ignore-lists ``/kaniko`` out of every snapshot (``worker/Dockerfile`` carries the mechanism). It
# ships one directory down, so the dev container's PATH must carry that directory too — the
# Dockerfile's landing path and this constant are one contract, pinned by a test.
WORKER_IMAGE_BUILDER_BIN_DIR = f"{WORKER_BIN_DIR}/imagebuilder"
VSIX_VOLUME_NAME = "vsix"
VSIX_MOUNT_PATH = f"{WORKER_MOUNT_ROOT}/share"
# The exec daemon (slice 125) is the SAME binary under a different baked symlink: the worker picks
# its mode from the argv[0] basename (D125), so ``cexecd`` — not ``worker`` — is what a tool sidecar
# runs. It takes exactly one argument, the socket path to bind, and serving it is what holds the
# container open (there is no keep-alive any more).
EXEC_DAEMON_BINARY = f"{WORKER_BIN_DIR}/cexecd"
GITHUB_CATALOG_KEY = {GithubLevel.rw: "github-rw"}

# The dev container's half of the `fleetAdmin` capability (slice 213). The endpoint keeps the
# controller Deployment's own variable name (`FLEET_ADAPTER_URL_ENV`) — one name for one fact on
# both hops — while the bearer's name is minted here, because what the controller reads is the
# Secret's NAME and what the pod gets is its VALUE.
FLEET_ADAPTER_TOKEN_ENV_VAR = "KUBECODER_MCP_TOKEN"

# A per-pod writable emptyDir mounted at /run/kubecoder on the dev container so the worker can
# create /run/kubecoder/env-name there (slice 052): /run is root-owned 0755 and the dev container
# runs as a non-root uid, so it cannot write to /run directly, and provisioning the directory in
# the dev image is out of scope. It is NOT a home overlay (the path is outside $HOME), so it is a
# standalone emptyDir + fixed-literal mount mirroring the ``state`` volume, not routed through
# _overlay_volume / HOME_OVERLAY_DIRS.
RUN_KUBECODER_VOLUME_NAME = "run-kubecoder"
RUN_KUBECODER_MOUNT_PATH = "/run/kubecoder"

# A per-pod ephemeral emptyDir holding the environment's managed policy — Claude Code's system-level
# memory (CLAUDE.md), its managed settings and the hook scripts they register (D137). Exactly two
# containers mount it: the policy-render init (``_policy_render_init``) writable, and the dev
# container read-only. No container that keeps running may mount it writable, a native sidecar
# included: the pod shares one process namespace, so the env uid reaches a running container's
# filesystem through ``/proc/<pid>/root``. Per-pod + unshared: the policy is per-env, so it must
# never leak between envs or persist across pods. /etc/claude-code is outside $HOME (and /etc is
# root-owned, but the pod-level fsGroup = env uid makes the emptyDir group-writable), so it is a
# standalone emptyDir + fixed-literal mount mirroring /run/kubecoder — NOT routed through
# _overlay_volume / HOME_OVERLAY_DIRS.
ETC_CLAUDE_CODE_VOLUME_NAME = "etc-claude-code"
ETC_CLAUDE_CODE_MOUNT_PATH = "/etc/claude-code"

# The manifest's ``secretFiles`` keys, each the file ``/run/secrets/<key>``: one Secret volume over
# the catalog Secret selecting only those keys, mounted whole on the dev container and every
# tool-parity sidecar. A whole-volume mount (no subPath) is what lets the kubelet refresh a rotated
# key in a running pod, and a Secret volume is tmpfs, so no key reaches node disk. The kubelet
# writes the files as root with their group the pod's ``fsGroup`` (the env uid's), so the non-root
# env user reads them through 0440's group bit. The path is free only while the pod turns off the
# SA-token automount, whose ``/var/run/secrets/...`` mount lands beneath it on an image linking
# ``/var/run`` to ``/run``.
SECRET_FILES_VOLUME_NAME = "secret-files"
SECRET_FILES_MOUNT_PATH = "/run/secrets"
SECRET_FILES_MODE = 0o440

# Shared per-pod runtime scratch mounted into the dev container AND every tool sidecar (D117), so a
# unix socket / runtime path (VS Code IPC, a /tmp build artefact, an X/wayland socket) made in one
# is reachable from the other — a tool sidecar shares the dev container's /tmp + /run/user/<uid>
# namespace, differing only by which binaries the image ships. Plain emptyDirs (A5): every container
# runs as uid ``storage.home_uid`` under ``fsGroup``, and no TMPDIR/XDG_RUNTIME_DIR env var is set
# (mounts only). ``emptyDir`` carries no mode field, so the shared /tmp's sticky bit comes from a
# root init ``chmod`` instead (``_home_seed_init``); /run/user/<uid> keeps the kubelet's mode. No
# service sidecar mounts either volume, and past the tool sidecars above (native sidecars, so
# ``initContainers`` entries themselves) the only init container that mounts one is that same moding
# init — shared /tmp alone. The fixed names are disjoint from every other pod volume (worker/
# env-config/work/state/run-kubecoder/etc-claude-code/home/home-*/svc-*/kubeconfig/shm-*).
SHARED_TMP_VOLUME = "shared-tmp"
RUN_USER_VOLUME = "run-user"

# Where a PARITY tool sidecar's exec daemon binds its socket (slice 125): a file named for the
# container it serves, directly in the shared ``/run/user/<uid>`` runtime emptyDir both the dev
# container and every parity sidecar already mount at the same path (D117/A5) — so one path serves
# the daemon that binds it and the ``cexec`` that dials it, with no new volume and no new mount. The
# emptyDir root is the deepest directory available: the daemon binds and never creates directories,
# and a subdirectory of the volume could only be made by the kubelet (as root, ungroup-writable) or
# by a container that starts too late to be of use.
EXEC_SOCKET_PREFIX = "cexec-"

# The image builder's two ``/kubecoderenvtools`` mounts, the operator-chosen nonstandard prefix
# that keeps its paths from colliding with anything a build might want to write.
# Both are SIBLINGS under it: a mount nests inside an ImageVolume only where the mountpoint already
# exists in the image root, and this cluster silently ignores ``subPath`` on an ImageVolume (root
# ``docs/platform/cluster-quirks.md``). The ship image's root IS its ``bin`` directory, so mounting
# that root whole at IMAGE_BUILDER_WORKER_MOUNT_PATH puts the worker's binaries directly under it —
# the same shape the dev container gets one level up.
IMAGE_BUILDER_ENV_ROOT = "/kubecoderenvtools"
IMAGE_BUILDER_WORKER_MOUNT_PATH = f"{IMAGE_BUILDER_ENV_ROOT}/bin"
IMAGE_BUILDER_SOCKET_DIR = f"{IMAGE_BUILDER_ENV_ROOT}/var"
# The socket file inside the image builder's own dedicated emptyDir. The dev container mounts that
# same volume — it must, or the client cannot reach the socket — but at an ordinary fixed literal
# of its own (the ``/run/kubecoder`` shape), which is what keeps the ``/kubecoderenvtools`` prefix
# gated to the builder. Per-container: the volume reaches that sidecar and the dev container and
# nothing else, so the builder sees its own socket and no other container's.
IMAGE_BUILDER_SOCKET_FILE = "exec.sock"
IMAGE_BUILDER_SOCKET_DEV_ROOT = "/run/kubecoder-exec"

# The env-config ConfigMap's SECOND data key (D117): the per-tool activation map the worker's
# ``cexec`` reads. Its per-tool value is an OBJECT ``{"execSocket":…, "skipParityChecks":…,
# "activationWrapper":[…]?}`` — ``execSocket``/``skipParityChecks`` ALWAYS present (the socket to
# dial plus the run property), ``activationWrapper`` present only when the tool declares a
# wrapper — written for EVERY tool
# (``{}`` only when the manifest declares no tools). It is a sibling raw-JSON file, NOT a
# ``WorkerEnvConfig`` field, so it stays off the Go-codegen closure + the CI contracts drift gate.
# Mounted at ``TOOL_ACTIVATION_MOUNT_PATH`` (the same ``env-config`` volume already at
# ``/etc/kubecoder``) and pointed at by the dev-container ``KUBECODER_TOOL_ACTIVATION_JSON`` env
# var, paralleling ``KUBECODER_ENV_JSON``.
TOOL_ACTIVATION_CONFIG_KEY = "tool-activation.json"
TOOL_ACTIVATION_MOUNT_PATH = f"/etc/kubecoder/{TOOL_ACTIVATION_CONFIG_KEY}"

# ``~/.kube`` is a per-pod ephemeral emptyDir. The kubeconfig subPath mounts land INSIDE it
# (``_home_stack_mounts`` emits this overlay ahead of them), so the dir the pod sees is created
# fresh every start and its file set always equals the granted set. Without it the mounts land
# straight on the fleet-shared home, where the kubelet leaves a zero-byte mountpoint stub behind
# for each file — root-owned, so no in-pod process can remove it — and an env that was never
# granted a file still shows it. Being per-pod also makes the dir writable
# by the env uid, so kubectl's discovery cache works.
KUBE_OVERLAY_DIRNAME = ".kube"
# Per-pod emptyDir home overlays: ephemeral, never image-seeded, never reaching the shared home
# (D116). Everything else is either the per-env persistent tier (SYSTEM_PERSISTENT_OVERLAY_DIRS)
# or the ``.local`` Kubernetes ImageVolume (see LOCAL_OVERLAY_DIRNAME / _volumes).
HOME_OVERLAY_DIRS: tuple[str, ...] = (KUBE_OVERLAY_DIRNAME,)
# The controller's built-in per-env persistent overlay dirs (D096): each is hostPath-backed
# under ``<env-id>/home/<dir>`` (not an emptyDir, not the shared home), starts empty, and
# survives a pod restart. Unioned-and-deduplicated with the profile's, the manifest's AND every
# selected toolchain's ``home_overlays`` by ``persistent_overlay_dirs``. Only the dirs the worker
# itself relies on are built in: the VS Code server trees keep a tunnel/remote session's installed
# servers per env, and ``.vscode-cli-data`` holds the tunnel's ``code_tunnel.json`` identity (per
# env, so it survives the pod — D088). A dir the dev image's own tools write (``.cache``) is the
# profile's to declare, and a toolchain's tool caches (e.g. npm's ``.npm``) the toolchain's. New
# entries are appended last so the existing entries' order stays stable.
SYSTEM_PERSISTENT_OVERLAY_DIRS = (
    ".vscode-cli-servers",
    ".vscode-server",
    ".vscode-remote-containers",
    ".vscode-cli-data",
)
# Where every container that sees the env's checkout mounts its per-env ``work/`` folder, and the
# root under which each shared repo is overmounted (:func:`shared_repo_mount_path`).
WORK_MOUNT_PATH = "/work"
# The per-env folder level under which each catalog service's persistent data subfolder lives
# (``<env-id>/sidecars/<subfolder>``); applied identically by the composer hostPath and storage.
SIDECARS_SUBDIR = "sidecars"
# The shared ZFS home volume, mounted at ``storage.home_path`` on the dev container and every
# tool sidecar — the only mount whose path is the home root itself.
HOME_VOLUME_NAME = "home"
# ``.local`` is distributed as a k8s ImageVolume (the local-home image's root is its contents),
# mounted at ``$HOME/.local`` with no subPath — not an emptyDir, and not seeded.
LOCAL_OVERLAY_DIRNAME = ".local"
# The VS Code CLI's data dir, pointed at by ``VSCODE_CLI_DATA_DIR`` (see _dev_env). The dir itself
# is a per-env persistent overlay (SYSTEM_PERSISTENT_OVERLAY_DIRS), so its ``code_tunnel.json``
# tunnel identity survives the pod.
VSCODE_DATA_DIRNAME = ".vscode-cli-data"
# Single dotfiles the image owns; seeded once-if-absent into the shared home at start (a dir
# overlay can't project an individual file). ``.npmrc`` dropped (D116): the dev image bakes none,
# so its seed copy was a no-op.
HOME_DOTFILES = (".bash_logout", ".bashrc", ".profile")
# Where the home-seed init container sees the shared home (mounted aside, not over /home/<user>).
_SHARED_HOME_STAGE = "/shared-home"
# Where that same init sees the shared /tmp emptyDir — aside, so its own /tmp is not shadowed.
_SHARED_TMP_STAGE = "/shared-tmp"

# The init-container name the composer emits, factored so the reserved-name collision check
# (a tool name must not shadow it) and the emitting code share one source.
HOME_SEED_NAME = "home-seed"

# The run-to-completion init that renders the managed policy into ETC_CLAUDE_CODE_VOLUME_NAME, and
# the worker mode it runs: the SAME binary under another baked symlink (D125), off the worker
# ImageVolume, with no arguments. The name is reserved against a manifest tool like HOME_SEED_NAME.
POLICY_RENDER_NAME = "policy-render"
POLICY_RENDER_BINARY = f"{WORKER_BIN_DIR}/renderpolicy"

# Kubeconfig file-projection (D085): each catalog key the deployment's ``config.kubeconfigs``
# declares is projected as its own Secret volume (selecting exactly that key) + a subPath
# dev-container volumeMount that lands it as a FILE at ``~/.kube/<file>`` — by reference from the
# catalog (D031), never copied. Which files exist, what they are called and what they grant is
# the DEPLOYMENT's declaration, not the controller's: nothing here names a file, a catalog key or a
# cluster (D217), and a deployment declaring none projects none.

# The Samba ``/work`` sidecar (D139): controller-composed env-pod infrastructure, gated on the
# optional ``config.samba`` block. A native sidecar (init container, ``restartPolicy: Always``)
# that shares ``/work`` read-write over authenticated SMB on 445/TCP (no NetBIOS). It runs as
# **root** (``runAsUser: 0``) — ``smbd`` binds the privileged port 445 and the init script runs
# ``useradd``/``smbpasswd`` — overriding the pod-level env uid exactly as ``_home_seed_init`` does.
# It mounts ONLY ``/work`` + the chart ConfigMap (no home stack, no kubeconfig, no catalog secret),
# so an ``smbd`` compromise is structurally confined to ``/work`` (see the full posture in the root
# ``docs/platform/samba-work-share.md``).
SAMBA_CONTAINER_NAME = "samba"
SAMBA_PORT = 445
SAMBA_PORT_NAME = "samba"
# One configMap volume serves both subPath mounts. The name is disjoint from every other pod volume
# (worker/env-config/work/state/run-kubecoder/etc-claude-code/home/home-*/svc-*/kubeconfig/shm-*).
SAMBA_CONFIG_VOLUME = "samba-config"
SAMBA_SMB_CONF_KEY = "smb.conf"
SAMBA_SMB_CONF_PATH = "/etc/samba/smb.conf"
SAMBA_INIT_SCRIPT_KEY = "00-make-users.sh"
SAMBA_INIT_DIR = "/docker-entrypoint-init.d"
# The configMap volume's ``defaultMode``: 0o755 (= decimal 493) makes the subPath-mounted init
# script **executable** — load-bearing, because the samba image entrypoint execs ``$f`` directly
# under ``set -e``, so a non-executable script aborts the entrypoint before ``smbd`` binds 445.
SAMBA_CONFIG_MODE = 0o755

# The image builder (slice 140): controller-composed env-pod infrastructure in the samba style,
# gated on BOTH the optional ``config.kaniko`` block (the deployment can build) and the manifest's
# ``imageBuilder`` key (this environment does). A native sidecar (init container,
# ``restartPolicy: Always``) running the worker's ``kanikod`` build daemon off the ImageVolume; the
# dev container's ``kaniko`` client dials it over the shared socket emptyDir and streams the build
# context in. It runs as **root** (``runAsUser: 0``, overriding the pod-level env uid) because
# kaniko's executor unpacks image layers, and its whole mount set is the TWO
# ``/kubecoderenvtools`` mounts below — no ``/work`` at any path, which is what makes a ``RUN`` step
# reaching the environment's work dataset structurally impossible rather than merely unlikely.
IMAGE_BUILDER_CONTAINER_NAME = "kaniko"
IMAGE_BUILDER_DAEMON_BINARY = f"{IMAGE_BUILDER_WORKER_MOUNT_PATH}/kanikod"
# Where the client finds the socket, projected onto the dev container. Its ABSENCE is the signal
# the client reads for "this environment has no image builder" (worker ``internal/kaniko``), so it
# is composed on exactly the envs that get a builder and never stat-inferred in the pod.
IMAGE_BUILDER_SOCKET_ENV_VAR = "KUBECODER_IMAGE_BUILDER_SOCKET"

# The in-pod SSH transport (slice 170), gated on ``controllerConfig.sshd.enabled``: an unprivileged
# ``sshd`` the worker supervises inside the dev container. The listener binds **44522** in the pod
# (the control port's high/reserved convention, not the conventional 2222 — a project could
# legitimately expose that) and the env Service maps 22 onto it, so nothing in the pod binds a
# privileged port and the pod-level ``runAsUser`` is untouched. Enabling sshd also makes a
# previously port-less env acquire a Service, exactly as samba's port does.
SSHD_POD_PORT = 44522
SSHD_SERVICE_PORT = 22
SSHD_PORT_NAME = "ssh"
# Where the worker renders ``sshd_config``, ``authorized_keys``, the host key and its certificate:
# a per-pod ``medium: Memory`` emptyDir mounted on the DEV CONTAINER ONLY. Memory-backed and
# dev-only because the env's host PRIVATE key lives here — ``run-kubecoder`` is node-backed
# (``emptyDir: {}``) and mounted read-only on every tool/toolchain parity sidecar
# (:meth:`_sidecar_parity_mounts`), so it carries nothing SSH-related. A tmpfs page counts against
# the pod's memory limit and this holds four short files, hence the small cap. The name is disjoint
# from every other pod volume.
SSHD_VOLUME_NAME = "sshd"
SSHD_MOUNT_PATH = "/run/kubecoder-sshd"
SSHD_VOLUME_SIZE_LIMIT = "1Mi"


@dataclass(frozen=True)
class _KubeconfigProjection:
    """One kubeconfig file to project: which catalog key, the in-pod absolute file path, the
    filename component the subPath selects, the pod volume name, and the deployment's own
    description of the file (what the worker renders into the env's CLAUDE.md)."""

    catalog_key: str
    abs_path: str
    basename: str
    volume_name: str
    description: str


@dataclass(frozen=True)
class ComposedEnv:
    # Composes the env's ConfigMap for the IPv4 address its load balancer gave it, ``None`` while it
    # gave none. Composed after the rest: the address comes only once ``service`` has been applied,
    # and an env without a DNS name is reached at nothing else.
    config_map: Callable[[str | None], dict[str, Any]]
    secret: dict[str, Any]
    # None when the env exposes no ports — a LoadBalancer Service with no ``spec.ports`` is
    # invalid, and a port-less env (e.g. a bare claude-dev env reached only via the tunnel)
    # has nothing to front. A later manifest that adds ports gets a Service on the next bring-up.
    service: dict[str, Any] | None
    # One ClusterIP "front" Service per offloaded app port (D086, slice 026), carrying the
    # deployment's configured edge-offload annotations for the port's offload host.
    # Empty when no port opts into ``sslOffload``. Reconciled as a set, never restart-worthy, and
    # independent of the main LB Service above.
    front_services: list[dict[str, Any]]
    pod: dict[str, Any]


def short_tunnel_name(env_id: str) -> str:
    """A VS Code tunnel name ≤20 chars (de-risk #3): ``kubecoder-<6hex suffix of env-id>``."""
    return f"kubecoder-{env_id.rsplit('-', 1)[-1]}"[:20]


def persistent_overlay_dirs(manifest: Manifest, config: ControllerConfig) -> list[str]:
    """The env's per-env persistent overlay dirs (D096/D115): the controller system list, then the
    ``home_overlays`` of the profile the env's pod composes with (``manifest.profile``, or the
    default — so a recovery pod takes the default's), then each ``manifest.home_overlays`` entry,
    then every selected toolchain's ``home_overlays`` (in selector-declaration order) — each
    appended only if not already present, deduplicated by EXACT dirname across all four sources,
    preserving order (system → profile → manifest → toolchain). This single helper is the source of
    truth for BOTH the pod volumes/mounts (``_volumes`` / ``_dev_mounts``) AND the host
    ``home/<dir>`` mkdir+chown (``storage.ensure_env``), so the dirs the pod mounts always equal the
    dirs storage provisions."""
    dirs: list[str] = []
    for overlay in (
        *SYSTEM_PERSISTENT_OVERLAY_DIRS,
        *config.profile(manifest.profile).home_overlays,
        *manifest.home_overlays,
        *(
            overlay
            for _name, toolchain in _selected_toolchains(manifest, config)
            for overlay in toolchain.home_overlays
        ),
    ):
        if overlay not in dirs:
            dirs.append(overlay)
    return dirs


# Every controller built-in home-overlay dir whose derived volume name a profile/manifest/toolchain
# entry may not collide with: the local-home ImageVolume, the per-pod ephemeral emptyDirs
# (``HOME_OVERLAY_DIRS`` — ``.kube``), AND the system persistent list. A duplicate volume name is
# an invalid pod — EXCEPT a verbatim system-list entry, which is a legitimate dedup (handled in
# home_overlay_problem).
_RESERVED_OVERLAY_DIRS = (
    LOCAL_OVERLAY_DIRNAME,
    *HOME_OVERLAY_DIRS,
    *SYSTEM_PERSISTENT_OVERLAY_DIRS,
)


def validate_home_overlays(manifest: Manifest, config: ControllerConfig) -> None:
    """Reject a home-overlay set the controller can't realize, over the FULL effective set (D096/
    D115): the ``home_overlays`` of the profile the env composes with, then
    ``manifest.home_overlays``, then every selected toolchain's ``home_overlays`` — the order of
    :func:`persistent_overlay_dirs`. The rules are :func:`home_overlay_problem`'s.

    A pure, free-standing validator (not a composer method) so it can run both inside ``_pod``
    (the restart path composes a candidate but never provisions) AND from ``_bring_up`` *before*
    ``storage.ensure_env`` mkdir's anything (the create path, so a rejected create leaves no
    stray ``home/<bad>`` dir on disk). Calling it twice on the create path is harmless. Raises
    :class:`ManifestInvalid`, surfacing as restart's ``422`` / a create that enters recovery mode
    (D205) like the other admission guards. It runs after :func:`validate_catalog_names` on both
    seams, so the profile and every selector resolve. The contract layer already rejected
    blank/``/``/``.``/``..``/absolute manifest entries; a toolchain overlay is operator-authored
    config but the same derived-name + DNS-1123 checks apply so a typo surfaces cleanly rather than
    as an invalid pod.

    The profile's entries never raise here on their own: ``config.assert_profile_home_overlays``
    held each profile's list to these same rules at load. What they can meet here is a manifest or
    toolchain entry colliding with one of them — a manifest's ``cache`` beside the profile's
    ``.cache`` — which refuses that environment, and its recovery pod, composed with the default
    profile and no manifest or toolchain overlays, composes.
    """
    profile_name = manifest.profile or config.default_profile
    candidates: list[tuple[str, str]] = [
        (overlay, f"profile {profile_name!r}")
        for overlay in config.profile(manifest.profile).home_overlays
    ]
    candidates += [(overlay, "manifest") for overlay in manifest.home_overlays]
    for name, toolchain in _selected_toolchains(manifest, config):
        candidates += [(overlay, f"toolchain {name!r}") for overlay in toolchain.home_overlays]
    problem = home_overlay_problem(candidates)
    if problem is not None:
        raise ManifestInvalid(problem)


def home_overlay_problem(candidates: list[tuple[str, str]]) -> str | None:
    """Why the controller cannot realize a set of declared home overlays beside its own built-in
    ones, or ``None`` when it can. ``candidates`` are ``(entry, source)`` pairs in union order, the
    source naming who declared the entry (``manifest``, ``profile 'claude-dev'``…) for the message.

    The one rule set both seams hold a declared overlay to: :func:`validate_home_overlays` at
    compose over an env's whole effective set, and ``config.assert_profile_home_overlays`` at load
    over each profile's list alone — so a profile entry no environment on that profile could compose
    refuses the config, never an environment.

    The collision checks are all on the **derived** volume name ``_overlay_volume(entry)`` (=
    ``home-<entry.lstrip('.')>``), because that — not the authored string — is what becomes a
    k8s volume name and what a duplicate makes an invalid pod. The ONE unified rule (D115):

    1. **Dedup by EXACT dirname first** — an entry whose exact dirname was already accepted (a
       system-list member, or an earlier entry, even a repeat within one source) is a dedup →
       ``continue``, never a collision. This matches :func:`persistent_overlay_dirs`, which already
       silently dedups identical dirnames.
    2. **Built-in-tier collision** — a NON-verbatim dir whose derived ``vol`` is a reserved built-in
       name (the ImageVolume ``.local``, a per-pod ephemeral, or a system-list dir). So
       ``.vscode-server`` (a verbatim system-list member) is an allowed dedup, but
       ``vscode-server``/``local``/``.kube`` are rejected — the per-pod ``.kube`` emptyDir is not in
       the system list, so even its verbatim spelling is a collision rather than a dedup, and a
       second mount at ``$HOME/.kube`` would be an invalid pod.
    3. **Different-dotting collision** — two DIFFERENT dirnames deriving the same ``vol`` (e.g.
       manifest ``gradle`` + toolchain ``.gradle`` → both ``home-gradle``) cannot coexist; named
       with both sources.
    4. **DNS-1123/length** — ``vol`` is not a valid DNS-1123 label (≤63 chars on the derived name).

    Ordinary names (``.gradle``/``.m2``/``.cargo``/``.nuget``) pass.
    """
    system_verbatim = frozenset(SYSTEM_PERSISTENT_OVERLAY_DIRS)
    reserved_volumes = frozenset(_overlay_volume(d) for d in _RESERVED_OVERLAY_DIRS)
    seen_dirname: set[str] = set()  # exact dirnames already accepted (rule 1 dedup)
    seen_vol: dict[str, str] = {}  # derived vol -> the source/entry that first produced it
    for overlay, source in candidates:
        vol = _overlay_volume(overlay)
        if not (len(vol) <= 63 and DNS1123_LABEL.fullmatch(vol)):
            return (
                f"{source} home overlay {overlay!r} derives an invalid Kubernetes volume name "
                f"{vol!r} (must be a DNS-1123 label: lowercase alphanumerics and '-', ≤63 chars)"
            )
        if overlay in seen_dirname or overlay in system_verbatim:
            continue  # EXACT-dirname dedup (rule 1) — incl. a verbatim built-in persistent dir
        if vol in reserved_volumes:
            return (
                f"{source} home overlay {overlay!r} derives the volume name {vol!r}, which "
                "collides with a built-in home tier (the local-home ImageVolume, a per-pod "
                "ephemeral or a built-in per-env persistent dir)"
            )
        if vol in seen_vol:
            return (
                f"{source} home overlay {overlay!r} derives the volume name {vol!r}, already "
                f"derived by {seen_vol[vol]} — two entries cannot map to one volume"
            )
        seen_dirname.add(overlay)
        seen_vol[vol] = f"{source} home overlay {overlay!r}"
    return None


def normalized_shared_repos(
    manifest: Manifest, clone_host: str
) -> list[tuple[str, str, str, str | None]]:
    """Each ``shared`` extra as ``(path, repo_slug, url, ref)`` (D122). ``repo_slug`` is the SINGLE
    :func:`gitclient.repo_slug` derivation (m4), so the composed hostPath (via
    ``layout.shared_repo_rel_path``) equals ``storage.shared_repo_dir`` for the same url and the
    clone the pod mounts is exactly the one the controller populated. The pod's mounts and the file
    surface's translation of an in-pod path (``pod_paths``) both read the set from here. Assumes the
    urls already validated by :func:`validate_shared_repos`, so ``repo_slug`` never raises here."""
    return [
        (extra.path, repo_slug(extra.url, clone_host), extra.url, extra.ref)
        for extra in manifest.repos
        if extra.shared
    ]


def shared_repo_mount_path(path: str) -> str:
    """Where a shared repo's manifest ``path`` is overmounted in every container that mounts
    :data:`WORK_MOUNT_PATH`."""
    return f"{WORK_MOUNT_PATH}/{path}"


def validate_shared_repos(manifest: Manifest, config: ControllerConfig) -> None:
    """Reject a shared-repo set the controller can't realize (CT-03), a free-standing admission
    guard mirroring :func:`validate_home_overlays`: run inside ``_pod`` (the restart path composes a
    candidate but never provisions) AND from ``_bring_up`` *before* ``storage.ensure_env`` clones
    anything (the create path). Raises :class:`ManifestInvalid`, surfacing as restart's ``422`` / a
    create that enters recovery mode (D205) like the other admission guards.
    ``config`` supplies the deployment's ``github.cloneHost`` — the one host a shared repo may be
    served from.

    For each ``shared`` extra: parse its url to ``owner/Name`` (HTTPS on that host only, Q3) and
    derive the repo-slug via the SINGLE :func:`gitclient.repo_slug` source; reject an unparseable
    url or a derived slug that is not a valid DNS-1123 label (e.g. an empty slug). Then reject two
    shared repos deriving the same repo-slug (a dedup collision on different urls → one clone
    folder for two repos). A duplicate mount ``path`` is the contract's job now: ``Manifest``
    rejects a repeated ``repos[].path`` across all repos at parse (D134), strictly broader than a
    shared-only check."""
    seen_slug: dict[str, str] = {}  # repo-slug -> the url that first derived it
    for extra in manifest.repos:
        if not extra.shared:
            continue
        try:
            slug = repo_slug(extra.url, config.github.clone_host)
        except ValueError as exc:
            raise ManifestInvalid(str(exc)) from exc
        if not (len(slug) <= 63 and DNS1123_LABEL.fullmatch(slug)):
            raise ManifestInvalid(
                f"shared repo url {extra.url!r} derives an unsafe clone folder name {slug!r} "
                "(must be a DNS-1123 label: lowercase alphanumerics and '-', ≤63 chars)"
            )
        if slug in seen_slug:
            raise ManifestInvalid(
                f"shared repo url {extra.url!r} derives the clone folder {slug!r}, already "
                f"derived by {seen_slug[slug]!r} — two shared repos cannot share one clone folder"
            )
        seen_slug[slug] = extra.url


def validate_primary_repo_path(manifest: Manifest, repo: str) -> None:
    """Reject an extra repo landing in the PRIMARY repo's checkout directory (slice 130).

    The contract's own ``repos[].path`` dedup compares the extras against each other only: it never
    sees the env's create reference, so ``work/<repo_dir_name(repo)>`` is out of its reach. Neither
    collision is realizable. A ``shared`` extra overmounts the primary checkout at ``/work/<path>``
    with the other repo's clone — which also makes the primary reportable as ``shadowed`` dead
    weight and therefore EP-01-deletable, ``.kubecoder/config.yaml`` included. An ordinary extra
    never clones at all: clone-if-absent finds the primary's ``.git`` already in place. Both are
    refused rather than realized.

    Run at the same two admission seams as :func:`validate_shared_repos` — ``_bring_up`` before
    anything is cloned or provisioned, and the compose seam the restart path drives — but from
    :meth:`PodComposer.compose` rather than from ``_pod``, because only the former has the env's
    ``repo`` in scope. Compared on the EFFECTIVE path (the contract materializes a derived path at
    parse, so authored and derived participate alike) over EVERY extra, shared or not;
    :func:`manifest_reader.is_primary_checkout_dir` settles what counts as the same directory."""
    for extra in manifest.repos:
        if is_primary_checkout_dir(extra.path, repo):
            raise ManifestInvalid(
                f"repo path {extra.path!r} is the primary repo's checkout directory (the env's "
                f"own {repo!r} is cloned there) — give the extra repo a different path"
            )


def https_ports(manifest: Manifest, config: ControllerConfig) -> list[WorkerHttpsPort]:
    """The manifest's ``sslOffload`` ports, each with the number in the pod that the worker ends its
    HTTPS on, handed out in the manifest's order. Empty where the deployment has an HTTPS proxy,
    which ends it in front of the env. :func:`validate_https_ports` has held their count."""
    if config.exposure.has_https_proxy:
        return []
    asking = [p.port for p in manifest.ports if p.ssl_offload]
    return [
        WorkerHttpsPort(port=port, pod_port=pod_port)
        for port, pod_port in zip(asking, HTTPS_PORTS, strict=False)
    ]


def validate_https_ports(manifest: Manifest, config: ControllerConfig) -> None:
    """Reject more ``sslOffload`` ports than the worker has numbers of its own for. A check of the
    deployment's and not the manifest model's, since an HTTPS proxy takes any number of them."""
    asking = sum(p.ssl_offload for p in manifest.ports)
    if not config.exposure.has_https_proxy and asking > len(HTTPS_PORTS):
        raise ManifestInvalid(
            f"{asking} ports set sslOffload, and one environment has room for {len(HTTPS_PORTS)}"
        )


def required_catalog_keys(config: ControllerConfig) -> frozenset[str]:
    """The catalog keys the DEPLOYMENT declares for itself, as opposed to the names an operator's
    manifest declares: exactly the ``kubeconfigs`` entries' keys and the deployment-wide
    ``secrets`` values (D176 at the deployment altitude).

    ALL of them are required regardless of which env happens to be granted which file or declares
    which variable itself: the demarcation is who DECLARES the key, not per-key severity, and a
    deployment that declares a key the catalog cannot supply is broken for every env that would
    receive it. Derived from the projections' own sources rather than re-listed, so the two cannot
    drift.

    ``github-rw`` is deliberately NOT here: it is required only of an environment whose manifest
    asks for ``github: rw``, refused per name in :func:`validate_catalog_names` (D176). Nothing at
    controller startup depends on it — the clone token is an environment variable, not a catalog
    key."""
    return frozenset(entry.catalog_key for entry in config.kubeconfigs) | frozenset(
        config.secrets.values()
    )


def configured_grant_names(config: ControllerConfig) -> frozenset[str]:
    """The ``capabilities.<name>`` grant names this deployment declares — the admissible set an
    env's manifest is refused against (Ruling D1). A file with no grant is granted always and
    contributes no name."""
    return frozenset(entry.grant.name for entry in config.kubeconfigs if entry.grant is not None)


# ONE title for both unusable-catalog conditions on the RESTART seam's 503, settled here so the two
# cannot drift into separate wordings. It names the CATALOG: neither condition is a fault in the
# operator's ``.kubecoder/config.yaml``, and a title saying so would send them to fix a file that is
# fine. The bring-up seam has no use for it — it takes the same refusal into recovery mode (D205),
# where the message rides that mode's own error entry.
CATALOG_UNAVAILABLE_TITLE = "the secret catalog is unavailable"


class CatalogUnavailable(Exception):
    """The catalog Secret is not usable — it could not be read **at all** (absent, or the API read
    failed), or it read fine but omits a key the deployment declares for itself
    (:func:`required_catalog_keys`).

    Deliberately **not** a :class:`ManifestInvalid`. Nothing about the manifest is wrong, so this
    must not reach the ``validation_error`` mapping that exception carries on restart, and the two
    are titled apart wherever they surface. At bring-up
    they share ONE outcome — the environment enters recovery mode (D205) rather than dying, because
    a catalog nobody can read leaves nothing to compose with and the floor needs none of it. It is
    an upstream dependency failure, which is why the restart seam answers ``503`` rather than
    ``422``.

    Kept strictly separate from "the catalog read fine but a manifest names a key it lacks", which
    stays a ``ManifestInvalid``. Collapsing an unreadable catalog into an empty admissible set would
    turn one failed read into a fleet-wide admission outage hitting every running env's next
    restart — the whole reason the two branches exist."""


class SecretCatalog:
    """The single live source of the admissible secret names: the **key set** of the
    catalog Secret named by ``Settings.catalog_secret_name``.

    Uses the Secret's ``data`` **keys only, never a value**: composition needs the names, and
    catalog secrets reach a pod by ``secretKeyRef`` (D031). The one reader of a value is
    :mod:`.secret_checksums`; see ``docs/kubernetes/secrets-and-kubeconfig.md``.

    One cluster read per resolution, no cache. Resolution happens per bring-up attempt and per
    restart, not per projection pass, so the read is cheap where it lands; a cache would instead
    make the delay between an update and the controller admitting the new key unpredictable,
    and that staleness window would become part of the admission contract."""

    def __init__(self, k8s: K8sClient, secret_name: str) -> None:
        self._k8s = k8s
        self._secret_name = secret_name

    @property
    def secret_name(self) -> str:
        """The Secret's name — also what the composer emits as ``secretKeyRef.name``, so the name
        the controller READS the catalog from and the name it REFERENCES cannot drift apart."""
        return self._secret_name

    def names(self, required_keys: frozenset[str]) -> frozenset[str]:
        """The admissible catalog key names, with the deployment's own required keys asserted.

        ``required_keys`` is the caller's, because only the composer side holds the
        :class:`ControllerConfig` that declares them (:func:`required_catalog_keys`) — passing it
        per call rather than storing it is what keeps the set asserted here identical to the set
        the same composer projects from.

        Raises :class:`CatalogUnavailable` for both fatal conditions, which the caller must not
        collapse into an empty set:

        - the Secret could not be read at all — absent (``get_secret`` returns ``None`` on 404) or
          any other ``ApiException`` (403, 500, timeout), which ``K8sClient._get`` re-raises;
        - the Secret read fine but omits a ``required_keys`` entry. A Secret with an
          empty or absent ``data`` map is THIS case, not the one above: read-OK-with-no-keys is not
          unreadable, and conflating them re-collapses the split."""
        from kubernetes.client.rest import ApiException

        try:
            secret = self._k8s.get_secret(self._secret_name)
        except ApiException as exc:
            raise CatalogUnavailable(
                f"the catalog Secret {self._secret_name!r} could not be read from the cluster "
                f"(API status {exc.status})"
            ) from exc
        if secret is None:
            raise CatalogUnavailable(
                f"the catalog Secret {self._secret_name!r} does not exist in namespace "
                f"{self._k8s.namespace!r}; no environment can be composed until it is created"
            )
        # KEYS only — the values are never touched. ``data`` is None on a Secret with no keys, which
        # is read-OK-with-no-keys: it falls through to the required-key check below and fails THERE,
        # naming what is missing, rather than being reported as an unreadable catalog.
        names = frozenset(secret.data or {})
        missing = required_keys - names
        if missing:
            raise CatalogUnavailable(
                f"the catalog Secret {self._secret_name!r} is missing "
                f"{', '.join(sorted(missing))}, which this deployment declares for itself and "
                "requires as a whole — not per environment. "
                "Add the key to that Secret, or check that whatever fills the Secret has synced it."
            )
        return names


def validate_catalog_names(
    manifest: Manifest, config: ControllerConfig, catalog_names: frozenset[str]
) -> None:
    """Refuse a manifest naming something the deployment does not offer — the ONE validator over
    every such name: ``profile`` (against ``config.profiles``), every ``services`` entry
    (``config.services``), every ``tools`` selector's ``use`` (``config.toolchains``), every
    ``secrets`` **value**, every ``secretFiles`` key and every catalog key a selected service's own
    catalog entry declares (all against ``catalog_names``), the ``github`` level's own catalog key,
    and every ``capabilities`` grant name (against ``config.kubeconfigs``).

    Raises :class:`ManifestInvalid`, which is what routes the refusal to its two destinations with
    no mapping code of its own: a ``422 validation-error`` on a RUNNING env's restart, with the old
    pod left alone, and RECOVERY MODE on every cold path (D205/D206).

    **One refusal names every miss**, so a config with three dangling names is fixed in one edit
    rather than one restart per name. The message is read twice — as the ``422``'s ``detail`` while
    the pod runs, and as the stored recovery refusal — so it states the bare fact and leaves the
    remedy to the seam that wraps it.

    Pure: ``catalog_names`` is the caller's already-resolved key set (a cluster read
    :meth:`PodComposer.catalog_names` pays for once per attempt), so this runs both inside
    ``compose`` — the only seam restart's candidate reaches — and from ``_bring_up``'s pre-provision
    region, where a refusal costs no mkdir. Calling it twice on the create path is harmless.

    NOT a refusal, and the distinction is the one most easily broken here: an **absent or empty**
    ``profile`` is a legitimate request for the default, not a mistake. ``ControllerConfig.profile``
    resolves ``name or default_profile``, so the check below is FALSY-gated to agree with it.

    The two conditions that stay fatal are not here: a catalog that cannot be read at all, and one
    missing a key the deployment declares for itself, both raise :class:`CatalogUnavailable` out of
    :meth:`SecretCatalog.names` while ``catalog_names`` is being resolved — the ``503`` line, where
    the operator's file is blameless. A manifest name unknown *because* the catalog is unusable
    therefore never reaches this function."""
    problems: list[str] = []

    if manifest.profile and manifest.profile not in config.profiles:
        problems.append(f"profile {manifest.profile!r} is not in the catalog")

    for name, _expose in normalized_services(manifest):
        service = config.services.get(name)
        if service is None:
            problems.append(f"service {name!r} is not in the catalog")
            continue
        # The catalog ENTRY's own declared keys, not the manifest's. The operator's file is
        # blameless here, but a sidecar started without one of them would be healthy-looking and
        # broken on every request, so it refuses alike.
        for key in sorted({key for key in service.secrets.values() if key not in catalog_names}):
            problems.append(
                f"service {name!r} needs the catalog key {key!r}, which the catalog does not hold"
            )

    for entry in manifest.tools:
        if isinstance(entry, ToolchainSelector) and entry.use not in config.toolchains:
            problems.append(f"toolchain {entry.use!r} is not in the catalog")

    for env_var, key in manifest.secrets.items():
        if key not in catalog_names:
            problems.append(
                f"secret {env_var} names the catalog key {key!r}, which the catalog does not hold"
            )

    for key in manifest.secret_files:
        if key not in catalog_names:
            problems.append(
                f"secretFiles names the catalog key {key!r}, which the catalog does not hold"
            )

    # The github token is required of the env that ASKS for it, not of the deployment as a whole
    # (D176): a deployment whose catalog holds no ``github-rw`` is fine until an env requests that
    # level, and then it is this env's manifest that is refused, by the same per-name rule as its
    # ``secrets``.
    github_key = GITHUB_CATALOG_KEY.get(manifest.capabilities.github)
    if github_key is not None and github_key not in catalog_names:
        problems.append(
            f"capability github: {manifest.capabilities.github.value} needs the catalog key "
            f"{github_key!r}, which the catalog does not hold"
        )

    # A grant name is the DEPLOYMENT's (a ``kubeconfigs`` entry declares it), so a manifest naming
    # one this deployment does not declare — a typo, or a key retired by a deployment that renamed
    # its grants — is refused with the admissible names listed rather than silently ignored.
    grant_names = configured_grant_names(config)
    declared = ", ".join(sorted(grant_names)) if grant_names else "none"
    for name in sorted(set(manifest.capabilities.grants) - grant_names):
        problems.append(
            f"capability {name!r} is not a grant this deployment declares (it declares: {declared})"
        )

    if problems:
        raise ManifestInvalid("; ".join(problems))


def _zero_memory_request(container: dict[str, Any]) -> None:
    """Book **no** memory request for a composed container that declares a memory limit (D124).

    Kubernetes defaults an omitted request **to the container's limit**, in the API server's
    defaulting pass — *before* admission plugins run, so a namespace ``LimitRange`` carrying
    ``defaultRequest.memory: "0"`` never reaches a container that declares a limit. A limits-only
    container therefore books its full limit as a scheduling request. Capacity here is governed
    solely by the environment *count* cap (``maxEnvironments``), so the composer writes
    ``requests.memory: "0"`` itself: limits still cap per-container usage, but the scheduler-facing
    request is 0 — a deliberate overcommit (``docs/lifecycle/admission.md``).

    **Memory only.** No other resource key ever gains a request.

    An **explicit** ``requests.memory`` — the author's deliberate choice, including an explicit
    ``"0"`` — always wins and is never overwritten. A container with no memory limit (or no
    ``resources`` at all, like the two run-to-completion inits) is left alone: there is nothing for
    Kubernetes to mirror.

    An **empty** ``requests`` declares no memory request, so it is zeroed like an absent one: a bare
    ``requests:`` line in the config/chart YAML parses to ``None``, and treating that as "leave it
    alone" would hand the container straight back to Kubernetes' mirroring — the #209 booking,
    restored silently, on a container whose spec looks like it opts out of requests. ``resources``
    is an unvalidated raw ``dict[str, Any]`` on every path (``config.py``), so a value that is
    neither a mapping nor empty is a shape the composer cannot extend: it passes through exactly as
    authored, and the pass never raises on it.

    The rewrite is **copy-on-write**, deliberately: every builder *shallow*-copies its container,
    so the nested ``resources`` block is still the object living in :class:`ControllerConfig` (and,
    for the profile/service/toolchain raw dicts, in the very dict that config was validated from),
    shared by every env and all four bring-up threads. Mutating it in place would write an explicit
    request back into the config — after which every later compose would take the preserve branch
    and quietly stop zeroing."""
    resources = container.get("resources")
    if not isinstance(resources, dict):
        return
    limits = resources.get("limits")
    if not isinstance(limits, dict) or "memory" not in limits:
        return
    requests = resources.get("requests")
    if requests is None:
        requests = {}  # absent, or a bare ``requests:`` line — YAML renders that one as ``None``
    if not isinstance(requests, dict) or "memory" in requests:
        return
    container["resources"] = {**resources, "requests": {**requests, "memory": "0"}}


def recovery_manifest(repo: str) -> Manifest:
    """THE RECOVERY SHAPE (slice 151, D205): the constant manifest a ``recovery`` env is composed
    from — a floor derived from nothing the repo or the catalog says.

    Config- and catalog-independence **is** the load-bearing property here, not an implementation
    detail: the floor is the safety net a broken configuration falls into, so anything it read from
    that configuration could break it exactly when it is needed. Hence no profile (the deployment's
    default resolves, its own home overlays with it — held at config load to every rule a profile
    alone can break, so they cannot refuse the floor), no services, no tools, no ports, no home
    overlays of its own, no extra or shared repos,
    no secrets or secret files, and no kubeconfig grant (it can name none: the grant names are the
    deployment's) — and ``github: none``, because a recovery pod is not the environment the operator
    declared and gets no token it did not compose for (R4). A future "could recovery also mount X"
    is a decision to re-take, not a gap to fill.

    No kubeconfig reaches the floor whatever the deployment's grant defaults say: the projection is
    composed against an empty catalog-name set (:meth:`PodComposer._kubeconfig_projections`), and
    the worker is told about that same empty list, so it describes no file the pod does not carry
    (D085).

    What still rides is the env's own IDENTITY, which is not configuration input: its repo — hence
    ``cwd``, so the dev lands in the checkout they are here to fix — its display name, its tokens
    and its dataset, all of which the composer applies to every pod regardless of manifest content.

    Deliberately NOT :func:`manifest_reader.build_default_manifest`: that is D060's absent-file
    onboarding manifest, it is per-deployment configuration (``defaultManifest.github`` is ``rw`` on
    this deployment), and composing the floor through it would rebuild the inference this design
    deletes."""
    return Manifest(
        cwd=repo_dir_name(repo),
        capabilities=ManifestCapabilities(github=GithubLevel.none),
    )


class PodComposer:
    def __init__(
        self,
        config: ControllerConfig,
        namespace: str,
        catalog: SecretCatalog,
        deployment_id: str,
        fleet_adapter: FleetAdapter | None = None,
        node_name: str | None = None,
        own_address: OwnAddress | None = None,
    ) -> None:
        # ``deployment_id`` is this controller deployment's identity (``Settings.deployment_id``,
        # D156) — a per-process constant like the namespace and the catalog Secret name, so it is
        # taken at construction, not per compose(). REQUIRED, deliberately: a defaulted parameter
        # would let a composition root ship an UNSTAMPED pod (→ an env the boot roll can never see
        # as fresh, restarted on every controller start) without anything failing.
        #
        # ``catalog`` is the live admissible-name source, injected here for the same reason: the
        # Secret's NAME is a per-process constant, so the reader that owns it is one too. It carries
        # that name, so the composer has a single source for both what it ADMITS (the key set, read
        # per composition) and what it REFERENCES (``secretKeyRef.name``) — they cannot drift.
        #
        # ``fleet_adapter`` is ``Settings.fleet_adapter`` — what the chart handed this deployment
        # for the ``fleetAdmin`` capability. It DOES default, unlike the two above, because None is
        # a real deployment state rather than an unset one: a stage whose chart predates the values
        # composes every env exactly as it always did, and an env that asks is warned by the
        # projection. Both composition roots pass it.
        #
        # ``node_name`` is ``Settings.node_name``, the node an empty placement means
        # (:meth:`_affinity`). None is a controller that was not told its node, which composes no
        # pod under an empty placement and every pod under a labelled one.
        #
        # ``own_address`` is where the pod's manual pointer comes from, read at each compose. None
        # goes by ``externalBaseUrl`` alone. Both composition roots pass theirs.
        self._config = config
        self._namespace = namespace
        self._catalog = catalog
        self._catalog_secret_name = catalog.secret_name
        self._deployment_id = deployment_id
        self._fleet_adapter = fleet_adapter
        self._node_name = node_name
        self._own_address = own_address or OwnAddress(config)

    def catalog_names(self) -> frozenset[str]:
        """Resolve the live admissible catalog key set — a cluster read, not a free call. Raises
        :class:`CatalogUnavailable` if the catalog Secret cannot be read or omits one of the keys
        this deployment declares for itself (:func:`required_catalog_keys`).

        The ONE resolution a bring-up attempt or a restart makes: both seams call this and hand the
        set to :meth:`compose`, which never reads the catalog itself. That is what couples the
        create path's two consumers of it — :func:`validate_catalog_names`, which refuses the
        environment before anything is provisioned, and composition itself — to one answer. Two
        reads could disagree: the Secret can change at any time and the slow clone/chown region
        sits between them, so a manifest admitted by the first read could be refused by the second
        with the env's storage already provisioned.

        The create seam calls it inside its manifest ``try``, still ahead of ``storage.ensure_env``:
        neither condition is fatal — both enter recovery mode (D205) — but the resolution has to
        precede the provisioning it decides."""
        return self._catalog.names(required_catalog_keys(self._config))

    def facility_images(self, manifest: Manifest) -> frozenset[str]:
        """The environment-facility image references a pod composed from ``manifest`` carries —
        the ones a bring-up resolves to digests and hands :meth:`compose` as ``images`` (D274):
        the profile's dev image (the dev container and both inits that run it), each selected
        service and toolchain, the image builder and the local-home volume. The worker, vsix and
        samba pins and inline manifest tools are not facility. Reads only the deployment's config,
        for a manifest the pre-provision validators have admitted."""
        profile = self._config.profile(manifest.profile)
        refs = [profile.main_container.get("image"), self._config.images.local_home]
        refs += [
            self._config.services[name].container.get("image")
            for name, _ in normalized_services(manifest)
        ]
        refs += [
            toolchain.container.get("image")
            for _, toolchain in _selected_toolchains(manifest, self._config)
        ]
        builder = self._image_builder(manifest)
        if builder is not None:
            refs.append(builder.image)
        return frozenset(ref for ref in refs if ref)

    def compose(
        self,
        env_id: str,
        repo: str,
        manifest: Manifest,
        control_token: str,
        self_action_token: str,
        checksum_key: str,
        name: str | None,
        *,
        catalog_names: frozenset[str],
        images: Mapping[str, PinnedImage] | None = None,
        overflow_lease: str | None = None,
    ) -> ComposedEnv:
        # ``overflow_lease`` is the timer id an overflow start's pod is annotated with
        # (:data:`OVERFLOW_LEASE_ANNOTATION`); ``None`` composes a pod with no lease.
        #
        # ``name`` is the env's optional display name (slice 052), threaded down to the dev
        # container's ``KUBECODER_ENVIRONMENT_NAME`` env var (omitted when None — never on the
        # manifest/WorkerEnvConfig, so it stays off the worker Go-codegen closure — A2a/CN-01).
        #
        # Refuse a dangling catalog-backed name HERE, ahead of the profile lookup on the next line
        # and of the ``config.services[...]`` reads in the ConfigMap + Service builders below (their
        # kwargs evaluate before ``_pod``'s, where the other guards sit). This is the only placement
        # that reaches the RESTART seam AND the only one that is early enough: a check made after
        # those kwargs have already dereferenced the catalog is a raw KeyError → a generic 500.
        # Every dereference below therefore indexes a name this has proven present.
        #
        # ``catalog_names`` is the caller's already-resolved key set and is never re-read here: the
        # create seam decides the ``sidecars/<subfolder>`` dirs off the same set before this method
        # is reached (:meth:`catalog_names`).
        #
        # ``images`` is the bring-up's resolution of :meth:`facility_images` (D274), made before
        # this call because composition does no network I/O. A facility reference it maps is
        # composed as its entry says; every other reference as written.
        validate_catalog_names(manifest, self._config, catalog_names)
        # The one admission guard that cannot live in ``_pod`` with the other two: the collision it
        # refuses is defined against the env's ``repo``, which ``_pod`` is not handed. It runs ahead
        # of every builder below because two of them would otherwise realize the collision —
        # ``_worker_env``'s ``repo_dirs`` and ``_shared_repo_mounts``' overmount of the primary
        # checkout. The create path calls it earlier too, before provisioning; it is pure.
        validate_primary_repo_path(manifest, repo)
        validate_https_ports(manifest, self._config)
        profile = self._config.profile(manifest.profile)
        # ONE resolution of the kubeconfig files this env gets (D085), handed to the worker input
        # and to the pod alike: what the pod mounts and what the worker is told it may use are the
        # same list, so they cannot disagree.
        kubeconfigs = self._kubeconfig_projections(manifest, catalog_names)
        deployment_secrets = self._deployment_secrets(manifest, catalog_names)
        return ComposedEnv(
            config_map=partial(self._env_config_map, env_id, repo, manifest, profile, kubeconfigs),
            secret=self._control_secret(env_id, control_token, self_action_token, checksum_key),
            service=self._service(env_id, manifest),
            front_services=self._front_services(env_id, manifest),
            pod=self._pod(
                env_id,
                manifest,
                profile,
                name,
                kubeconfigs=kubeconfigs,
                deployment_secrets=deployment_secrets,
                images=images or {},
                overflow_lease=overflow_lease,
            ),
        )

    def compose_recovery(
        self,
        env_id: str,
        repo: str,
        control_token: str,
        self_action_token: str,
        checksum_key: str,
        name: str | None,
        *,
        images: Mapping[str, PinnedImage] | None = None,
        overflow_lease: str | None = None,
    ) -> ComposedEnv:
        """Compose the env's objects from the constant floor (:func:`recovery_manifest`) — the pod a
        bring-up applies when it refuses the env's own configuration (slice 151, R3).

        Composed with an **empty** catalog-name set, not with the live one: resolving the catalog is
        exactly what one of the faults routed here is, so the floor references NO key of the catalog
        Secret — not the operator's declarations (it names none) and not the deployment's own
        kubeconfigs or deployment-wide secrets, which the empty set drops
        (:meth:`_kubeconfig_projections`, :meth:`_deployment_secrets`). A pod holding a
        non-optional volume out of a Secret that may not exist would be created and then never
        started by the kubelet, in the one case the floor exists for. That is what makes the
        recovery pod identical whatever the catalog happens to hold — or fail to."""
        return self.compose(
            env_id,
            repo,
            recovery_manifest(repo),
            control_token,
            self_action_token,
            checksum_key,
            name,
            catalog_names=frozenset(),
            images=images,
            overflow_lease=overflow_lease,
        )

    # --- env.json ConfigMap (the worker input contract) -------------------------------

    def _worker_env(
        self,
        env_id: str,
        repo: str,
        manifest: Manifest,
        profile: ProfileConfig,
        kubeconfigs: list[_KubeconfigProjection],
        address: str | None,
    ) -> WorkerEnvConfig:
        # The tunnel block is composed iff the DEPLOYMENT enabled it (slice 171) — neither the
        # manifest nor the profile carries a tunnel setting, and ``autoStart`` comes from that same
        # block. Absence is the wire signal for "capability not composed": the worker runs neither
        # tunnel setup step and answers 409 capability-unavailable on the tunnel routes, which the
        # controller's proxy routes relay unchanged.
        tunnel = (
            WorkerCodeTunnel(
                auto_start=self._config.code_tunnel.auto_start,
                tunnel_name=short_tunnel_name(env_id),
            )
            if self._config.code_tunnel.enabled
            else None
        )
        exposure = self._config.exposure
        host = reached_at(env_id, dns_suffix=exposure.dns_suffix, address=address)
        # The sshd block (slice 170) is composed iff the DEPLOYMENT enables the transport — there is
        # no per-env override and no start/stop. Absence is the wire signal for "capability not
        # composed": the worker then answers 409 capability-unavailable on both sshd routes and
        # reports ``state: disabled``. ``authorizedKeys`` passes through verbatim and is read once
        # at env start, so an edited list takes effect on the next roll like the rest of this file.
        # ``port`` is the IN-POD listener, not the 22 the Service publishes.
        sshd = (
            WorkerSshd(
                port=SSHD_POD_PORT,
                authorized_keys=list(self._config.sshd.authorized_keys),
            )
            if self._config.sshd.enabled
            else None
        )
        # The env's repo directories in clone order: the primary repo's dir name (from the
        # single source the controller actually checks out into — never re-split here, so it
        # can't drift) then each extra's path verbatim. The worker uses these for launch-cwd
        # candidate discovery; it still never clones (D045).
        repo_dirs = [repo_dir_name(repo)] + [extra.path for extra in manifest.repos]
        service_resources = {
            entry.use: entry.resources
            for entry in manifest.services
            if isinstance(entry, ServiceSelector)
        }
        return WorkerEnvConfig(
            env_id=env_id,
            cwd=manifest.cwd,
            host=host,
            dns_name=naming.dns_name(env_id, dns_suffix=exposure.dns_suffix),
            # The profile this very compose sized the dev container with, so the pod's own file
            # states the limit the pod runs under rather than the one its manifest asks for today.
            memory_limit=profile_memory_limit(profile),
            repo_dirs=repo_dirs,
            github=WorkerGithub(level=manifest.capabilities.github),
            code_tunnel=tunnel,
            sshd=sshd,
            https_ports=https_ports(manifest, self._config),
            preamble=WorkerPreamble(instructions=manifest.preamble.instructions),
            instruction_sections=self._instruction_sections(manifest),
            # The ports and services THIS pod is composed with, out of the same fold and the same
            # URL derivation the env card is projected from (D134), so the file the pod reads and
            # the card the fleet reads cannot disagree about a port.
            ports=application_ports(manifest, env_id, host=host, exposure=exposure),
            services=[
                WorkerService(
                    name=name,
                    exposed_ports=service_exposed_ports(self._config.services[name], expose, host),
                    memory_limit=_service_memory_limit(
                        self._config.services[name], service_resources.get(name)
                    ),
                )
                for name, expose in normalized_services(manifest)
            ],
            packages=manifest.packages,
            setup=manifest.setup,
            # The very list compose() projected volumes and mounts from, so the worker never
            # describes a kubeconfig the pod did not mount (D085), and every description is the
            # deployment's own words (D217).
            kubeconfigs=[
                WorkerKubeconfig(file=proj.basename, description=proj.description)
                for proj in kubeconfigs
            ],
            # The same two-key gate the pod shape reads (slice 140), so the flag the worker's
            # rendered CLAUDE.md keys its builder guidance off is true exactly where a builder
            # container exists — never off the manifest key alone.
            image_builder=self._image_builder(manifest) is not None,
            # The same two-key gate the pod shape reads (slice 213), so the flag the worker keys
            # its adapter registration off is true exactly where the dev container carries the
            # endpoint and the bearer — never off the manifest key alone.
            fleet_admin=self._fleet_admin(manifest) is not None,
            # The same block presence the sidecar fold below gates on (D139), so the flag is true
            # exactly where the pod carries the Samba /work sidecar.
            samba=self._config.samba is not None,
            # The very value :meth:`_confine` stamps on this pod's containers, so the worker reads
            # a profile exactly where its containers carry one.
            sandbox_app_armor_profile=self._config.sandbox_app_armor_profile,
            control_port=CONTROL_PORT,
        )

    def _instruction_sections(self, manifest: Manifest) -> list[InstructionSection]:
        """Project each in-use service/tool's ``instructions`` blurb into the worker env config
        (D147). One :class:`InstructionSection` per in-use service/tool whose *resolved*
        instructions text is non-empty, in the pinned deterministic order the worker's
        ``kc env describe`` renders them in: **services in manifest order, then tools in
        ``manifest.tools`` declaration order** (inline tools and toolchain selectors interleaved
        exactly as authored).

        Service and toolchain text is sourced from the SHARED catalog (``ServiceConfig`` /
        ``ToolchainConfig``) — the same blurb renders in every env using that catalog entry — while
        an inline ``ManifestTool`` carries its OWN ``.instructions`` (no catalog entry to inherit
        from). The catalog ``ToolchainConfig`` — never the selector, which has no ``instructions``
        field — is a selector's source. A single ordered pass over ``manifest.tools`` (indexing the
        resolved toolchains by ``use``) keeps inline tools and selectors in authored order. Empty
        (``""``) instructions contribute NO entry."""
        sections: list[InstructionSection] = []
        for name, _expose in normalized_services(manifest):
            instructions = self._config.services[name].instructions
            if instructions:
                sections.append(InstructionSection(name=name, instructions=instructions))
        selected = dict(_selected_toolchains(manifest, self._config))
        for entry in manifest.tools:
            if isinstance(entry, ToolchainSelector):
                name = entry.use
                instructions = selected[name].instructions
            else:
                name = entry.name
                instructions = entry.instructions
            if instructions:
                sections.append(InstructionSection(name=name, instructions=instructions))
        return sections

    def _env_config_map(
        self,
        env_id: str,
        repo: str,
        manifest: Manifest,
        profile: ProfileConfig,
        kubeconfigs: list[_KubeconfigProjection],
        address: str | None,
    ) -> dict[str, Any]:
        env_json = self._worker_env(
            env_id, repo, manifest, profile, kubeconfigs, address
        ).model_dump_json(by_alias=True)
        # The per-tool activation map rides alongside env.json as a sibling raw-JSON data key
        # (D117/D144/A2), NOT a WorkerEnvConfig field, so it stays off the Go-codegen closure.
        # Always present ({} only when the manifest declares no tools).
        return {
            "apiVersion": "v1",
            "kind": "ConfigMap",
            "metadata": self._meta(naming.env_config_map_name(env_id), env_id),
            "data": {
                "env.json": env_json,
                TOOL_ACTIVATION_CONFIG_KEY: json.dumps(self._tool_activation_map(manifest)),
            },
        }

    def _tool_activation_map(self, manifest: Manifest) -> dict[str, dict[str, Any]]:
        """The per-tool activation map (D117/A2, IC-02): one OBJECT per inline tool / selected
        toolchain, keyed by the k8s container name the worker's ``cexec`` targets — an inline
        ``ManifestTool`` by ``.name``, a toolchain selector by ``.use`` (the same effective-name
        convention ``normalized_tools`` uses). Every entry ALWAYS carries ``execSocket`` (where
        that container's exec daemon listens, as the DEV container sees it) + ``skipParityChecks``
        (the run property, defaulting to ``False``); ``activationWrapper`` is added ONLY when the
        tool declares one (omitted entirely otherwise — never ``null``, never ``[]``). Written for
        EVERY tool (not just wrapper-declaring ones); the whole map is ``{}`` when composition emits
        no tool sidecar at all — a manifest declaring no ``tools``. The channel-object keys mirror
        the catalog authoring keys 1:1.

        ``execSocket`` is what makes a container reachable (slice 125): ``cexec`` refuses a target
        with no socket before it dials anything, so this map must carry an entry for exactly the
        containers that get a daemon — which is exactly the containers this fold emits. Service and
        samba sidecars are not in it and are not reachable."""
        activation: dict[str, dict[str, Any]] = {}
        for entry in _tool_parity_entries(manifest, self._config):
            value: dict[str, Any] = {
                "execSocket": _exec_socket_paths(
                    entry.name, self._config.storage.home_uid, image_builder=False
                )[1],
                "skipParityChecks": entry.skip_parity_checks,
            }
            if entry.activation_wrapper is not None:
                value["activationWrapper"] = entry.activation_wrapper
            activation[entry.name] = value
        return activation

    # --- per-env control Secret --------------------------------------------------------

    def _control_secret(
        self, env_id: str, control_token: str, self_action_token: str, checksum_key: str
    ) -> dict[str, Any]:
        # The per-env Secret carries BOTH per-env credentials: the surface-③ worker control token
        # and the surface-① self-action token (distinct keys, never interchanged — slice 039, D102).
        # Beside them, under ``data`` because it is handed over in its stored form, the key of the
        # env's secret checksums, which no container references (:mod:`.secret_checksums`).
        return {
            "apiVersion": "v1",
            "kind": "Secret",
            "metadata": self._meta(naming.control_secret_name(env_id), env_id),
            "type": "Opaque",
            "data": {"checksumKey": checksum_key},
            "stringData": {
                "controlToken": control_token,
                "selfActionToken": self_action_token,
            },
        }

    # --- env-tier LoadBalancer Service -------------------------------------------------

    def _service(self, env_id: str, manifest: Manifest) -> dict[str, Any] | None:
        ports: list[dict[str, Any]] = []
        # A port whose HTTPS the worker ends leads to the worker's number for it. The program keeps
        # its own, and the port's front Service goes on leading there. A udp port may have the same
        # number, and doesn't lead to the worker.
        worker_ends = {p.port: p.pod_port for p in https_ports(manifest, self._config)}
        for p in manifest.ports:
            target = worker_ends.get(p.port) if p.ssl_offload else None
            ports.extend(_service_port_entries(p.name, p.port, p.type, target=target))
        for name, expose in normalized_services(manifest):
            service_cfg = self._config.services[name]
            port_types = {sp.port: sp.type for sp in service_cfg.ports}
            for port in expose:
                port_type = port_types.get(port, PortType.tcp)
                ports.extend(_service_port_entries(f"{name}-{port}", port, port_type))
        # Toolchain exposed ports mirror the services branch (slice 054): <toolchain>-<port> naming,
        # the type read from the toolchain catalog's ``ports`` (default tcp). A toolchain exposing
        # nothing adds nothing.
        selected = dict(_selected_toolchains(manifest, self._config))
        for name, expose, is_selector in normalized_tools(manifest):
            if not is_selector:
                continue
            port_types = {sp.port: sp.type for sp in selected[name].ports}
            for port in expose:
                port_type = port_types.get(port, PortType.tcp)
                ports.extend(_service_port_entries(f"{name}-{port}", port, port_type))
        # The Samba /work sidecar's SMB port (D139): 445/TCP named 'samba', routed through
        # _service_port_entries so _reject_colliding_service_ports covers its name too. Adding it
        # also makes a previously port-less env acquire a Service (the SMB share must be reachable).
        if self._config.samba is not None:
            ports.extend(_service_port_entries(SAMBA_PORT_NAME, SAMBA_PORT, PortType.tcp))
        # The in-pod sshd (slice 170): 22/TCP named 'ssh' published onto the in-pod 44522. Like
        # samba's, adding it makes a port-less env acquire a Service: whenever sshd is enabled the
        # env must be reachable.
        if self._config.sshd.enabled:
            ports.extend(
                _service_port_entries(
                    SSHD_PORT_NAME, SSHD_SERVICE_PORT, PortType.tcp, target=SSHD_POD_PORT
                )
            )
        _reject_colliding_service_ports(ports)
        if not ports:
            return None  # nothing to expose → no Service (a port-less LoadBalancer is invalid)
        meta = self._meta(naming.service_name(env_id), env_id)
        meta["annotations"] = _render_annotations(
            self._config.exposure.service_annotations,
            host=naming.dns_name(env_id, dns_suffix=self._config.exposure.dns_suffix),
        )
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
        naturally skips non-http ports). Each carries the deployment's
        ``exposure.frontServiceAnnotations`` with the port's offload host and port number
        substituted, selects the env pod (same selector as the main Service), and exposes the port
        as a plain-HTTP TCP upstream. The object name and the substituted host both derive from
        ``naming`` so the cert/routing host and the read-model URL cannot drift (C2). Empty when
        no port is offloaded."""
        return [
            {
                "apiVersion": "v1",
                "kind": "Service",
                "metadata": {
                    "name": naming.front_service_name(env_id, p.name),
                    "namespace": self._namespace,
                    "labels": front_service_labels(env_id, p.name),
                    "annotations": _render_annotations(
                        self._config.exposure.front_service_annotations,
                        host=naming.offload_host(
                            env_id, p.name, dns_suffix=self._config.exposure.dns_suffix
                        ),
                        port=str(p.port),
                    ),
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

    def _pod(
        self,
        env_id: str,
        manifest: Manifest,
        profile: ProfileConfig,
        name: str | None,
        *,
        kubeconfigs: list[_KubeconfigProjection],
        deployment_secrets: dict[str, str],
        images: Mapping[str, PinnedImage],
        overflow_lease: str | None,
    ) -> dict[str, Any]:
        # ``kubeconfigs`` is compose()'s one resolution of the catalog-backed kubeconfig files
        # (:meth:`_kubeconfig_projections`), threaded to the volume builder and to every mount
        # builder that lands them, so the pod cannot mount a file it has no volume for (D085).
        uid = self._config.storage.home_uid
        # Resolve the toolchain selectors ONCE up front, before any config.toolchains[...]
        # dereference in the emission loop.
        selected = dict(_selected_toolchains(manifest, self._config))
        self._reject_reserved_tool_names(manifest, profile)
        # Reject an unrealizable home_overlays entry at the compose seam so the RESTART path (which
        # composes a candidate but never calls ensure_env) surfaces it as a 422 (D096/D115). The
        # CREATE path also calls this earlier in _bring_up, before provisioning — calling the pure
        # validator twice is harmless.
        validate_home_overlays(manifest, self._config)
        # Reject an unrealizable shared-repo url/slug (unparseable url, unsafe slug, duplicate
        # slug/path) at the same compose seam (D122), so the restart path surfaces it as a 422 and
        # the create path fails before ensure_env clones. Runs BEFORE normalized_shared_repos is
        # read in _volumes/_dev_mounts, so neither ever sees an unparseable url.
        validate_shared_repos(manifest, self._config)
        init_containers = [
            self._service_sidecar(env_id, manifest, entry.use, entry.resources)
            if isinstance(entry, ServiceSelector)
            else self._service_sidecar(env_id, manifest, entry, None)
            for entry in manifest.services
        ]
        for entry in manifest.tools:
            if isinstance(entry, ToolchainSelector):
                init_containers.append(
                    self._toolchain_sidecar(
                        env_id, manifest, entry, selected[entry.use], kubeconfigs
                    )
                )
            else:
                init_containers.append(self._tool_sidecar(env_id, manifest, entry, kubeconfigs))
        # The Samba /work sidecar (D139), gated on the config block: appended AFTER the service/tool
        # sidecars and BEFORE home-seed so home-seed stays the always-last init container.
        if self._config.samba is not None:
            init_containers.append(self._samba_sidecar(manifest))
        # The image builder (slice 140), gated on the chart block AND the manifest opt-in: appended
        # after samba and, like it, before home-seed — which stays the last init container.
        builder = self._image_builder(manifest)
        if builder is not None:
            init_containers.append(self._image_builder_sidecar(builder))
        # The two run-to-completion inits, after every native sidecar: both have exited before the
        # dev container starts.
        init_containers.append(self._policy_render_init(manifest, profile))
        init_containers.append(self._home_seed_init(profile))
        meta = self._meta(naming.pod_name(env_id), env_id)
        # The deployment stamp (D156) — every env pod self-identifies the deployment that composed
        # it, so the boot roll can tell a stale worker from a current one. It goes on the POD only —
        # _meta() is shared by every per-env object, and nothing reads the stamp off any other one.
        meta["annotations"] = {DEPLOYMENT_ID_ANNOTATION: self._deployment_id}
        if overflow_lease is not None:
            meta["annotations"][OVERFLOW_LEASE_ANNOTATION] = overflow_lease
        containers = [
            self._dev_container(env_id, manifest, profile, name, kubeconfigs, deployment_secrets)
        ]
        # The ONE seam every container builder converges on. Zeroing here rather than per-builder
        # means no builder can ship a request-booking container by omission: a memory limit with
        # no explicit request books 0 (D124), always.
        for container in (*init_containers, *containers):
            _zero_memory_request(container)
        # Every container but the inline tools and samba runs a facility image (D274), and container
        # names are unique within the pod, so those are excluded by name — samba only where it is
        # composed, since a toolchain may carry its name otherwise. The dev container's name is the
        # profile's, which the config does not require.
        as_written = {
            entry.name for entry in manifest.tools if not isinstance(entry, ToolchainSelector)
        }
        if self._config.samba is not None:
            as_written.add(SAMBA_CONTAINER_NAME)
        catalog_images: dict[str, str] = {}
        for container in (*init_containers, *containers):
            container_name = container.get("name")
            if container_name in as_written:
                continue
            written = _pin_image(container, "image", "imagePullPolicy", images)
            if written is not None and container_name is not None:
                catalog_images[container_name] = written
        if catalog_images:
            meta["annotations"][CATALOG_IMAGES_ANNOTATION] = json.dumps(
                catalog_images, sort_keys=True
            )
        volumes, catalog_image_volumes = self._volumes(env_id, manifest, kubeconfigs, images)
        if catalog_image_volumes:
            meta["annotations"][CATALOG_IMAGE_VOLUMES_ANNOTATION] = json.dumps(
                catalog_image_volumes, sort_keys=True
            )
        return {
            "apiVersion": "v1",
            "kind": "Pod",
            "metadata": meta,
            "spec": {
                "restartPolicy": "Always",
                # Share the pod's PID namespace across all containers (D117): retires the
                # tool-sidecar process isolation so a ``cexec`` session in a tool sidecar sees +
                # signals the dev container's processes (and vice-versa), like a single-machine dev
                # box. Pod-wide.
                "shareProcessNamespace": True,
                # Stop the kubelet from injecting Docker-link-style env vars
                # (``<SVCNAME>_SERVICE_HOST`` / ``_PORT`` …) for in-namespace Services: nothing in
                # KubeCoder reads them (the parts talk over REST via DNS), and they collide
                # visually with the real ``KUBECODER_*`` config. Pod-level, so the one setting
                # covers the dev container and every service/tool sidecar (#30).
                "enableServiceLinks": False,
                # Turn the kubelet's default SA-token automount OFF pod-wide (D136). The pod runs
                # under the namespace's default ServiceAccount and nothing in it calls the API
                # server, so no container has any use for a token; without this the kubelet would
                # still inject one into every container. Emitted as the literal ``False``, never
                # omitted.
                "automountServiceAccountToken": False,
                "securityContext": {"runAsUser": uid, "runAsGroup": uid, "fsGroup": uid},
                "affinity": self._affinity(),
                "tolerations": self._tolerations(),
                "initContainers": init_containers,
                "containers": containers,
                "volumes": volumes,
            },
        }

    def _reject_reserved_tool_names(self, manifest: Manifest, profile: ProfileConfig) -> None:
        """A tool name must not collide with a controller-emitted container name (CT-04/CT-08).

        The reserved set is *derived* from the names the composer actually emits: the profile's
        dev container name (read via ``.get("name")`` — ``main_container`` is an unvalidated dict
        per ``config.py``, and ``_dev_container`` never sets a name itself, so a name-less profile
        simply contributes no dev-name entry rather than raising ``KeyError``) plus the two
        run-to-completion init names. Tool-vs-tool / tool-vs-service collisions are already
        rejected at the slice-016 contract layer, so service-sidecar names are deliberately NOT in
        this set."""
        reserved = {
            name
            for name in (profile.main_container.get("name"), HOME_SEED_NAME, POLICY_RENDER_NAME)
            if name
        }
        # ``samba`` is a controller-emitted init-container name too (D139), but ONLY when the
        # config block is present (every other samba path is gated the same way — _pod/_service/
        # _volumes). Reserved conditionally so a tool named ``samba`` still composes on deployments
        # where samba is disabled and no such container is emitted; reserving it unconditionally
        # would wrongly reject that tool. Without it, a ``samba`` tool + samba enabled composes two
        # init containers named ``samba`` — rejected opaquely at apply, not as ManifestInvalid.
        if self._config.samba is not None:
            reserved.add(SAMBA_CONTAINER_NAME)
        # ``kaniko`` is reserved on the same conditional footing (slice 140): only where this
        # environment actually composes the builder, so a tool named ``kaniko`` still composes in an
        # env that did not opt in — including one still carrying the retired ``- use: kaniko``
        # selector, which now names nothing.
        if self._image_builder(manifest) is not None:
            reserved.add(IMAGE_BUILDER_CONTAINER_NAME)
        for name, _expose, _is_selector in normalized_tools(manifest):
            if name in reserved:
                raise ManifestInvalid(f"tool name {name!r} collides with a reserved container name")

    def _dev_container(
        self,
        env_id: str,
        manifest: Manifest,
        profile: ProfileConfig,
        name: str | None,
        kubeconfigs: list[_KubeconfigProjection],
        deployment_secrets: dict[str, str],
    ) -> dict[str, Any]:
        container = dict(profile.main_container)  # the profile's k8s container spec (D030)
        container["args"] = [WORKER_BINARY]
        container["env"] = self._dev_env(env_id, manifest, profile, name, deployment_secrets)
        container["ports"] = (
            [{"containerPort": CONTROL_PORT, "name": "control"}]
            # The sshd listener, declared for parity with the Service port that publishes it
            # (slice 170) — the same declaration the samba sidecar carries for 445.
            + (
                [{"containerPort": SSHD_POD_PORT, "name": SSHD_PORT_NAME}]
                if self._config.sshd.enabled
                else []
            )
            # And the worker's listeners for HTTPS, without a name, which could be one of the
            # manifest's ports'.
            + [{"containerPort": p.pod_port} for p in https_ports(manifest, self._config)]
            + [{"containerPort": p.port, "name": p.name} for p in manifest.ports]
        )
        container["readinessProbe"] = {
            "httpGet": {"path": "/readyz", "port": CONTROL_PORT},
            "initialDelaySeconds": 5,
            "periodSeconds": 5,
            "failureThreshold": 60,
        }
        container["volumeMounts"] = self._dev_mounts(manifest, kubeconfigs)
        self._confine(container)
        return container

    def _confine(self, container: dict[str, Any]) -> None:
        """Stamp the deployment's sandbox AppArmor profile on a container a sandboxed session's box
        is built in — the dev container and every tool sidecar, the ``cexec`` targets (slice 249).
        Merged over an authored ``securityContext``, the composer's ``appArmorProfile`` winning and
        every other authored key surviving; a new dict, because ``container`` is a shallow copy of
        a config-owned dict. A no-op while ``sandboxAppArmorProfile`` is unset."""
        profile = self._config.sandbox_app_armor_profile
        if profile is None:
            return
        container["securityContext"] = {
            **(container.get("securityContext") or {}),
            "appArmorProfile": {"type": "Localhost", "localhostProfile": profile},
        }

    def _dev_env(
        self,
        env_id: str,
        manifest: Manifest,
        profile: ProfileConfig,
        name: str | None,
        deployment_secrets: dict[str, str],
    ) -> list[dict[str, Any]]:
        """The dev container's env list: the platform block below, then the merged
        profile+manifest user `env` (D167), then the deployment-wide plain values
        (:meth:`_deployment_env`), then the deployment-wide catalog secret refs
        (:meth:`_deployment_secrets`), then the manifest's catalog secret refs.

        The single site that builds this list — every name the platform projects onto the dev
        container is a literal here, which is what the controller-side reserved-set drift guard
        in ``test_podcomposer.py`` composes against.
        """
        home = self._config.storage.home_path
        env: list[dict[str, Any]] = [
            {"name": "HOME", "value": home},
            # The dev image no longer bakes a timezone; the controller projects the configured
            # one so the env pod keeps correct local time (verbatim pass-through).
            {"name": "TZ", "value": self._config.timezone},
            {
                # ``/opt/kubecoder/bin`` is prepended so ``worker``, ``cexec`` (its baked-in symlink
                # — D079), and ``kc`` (the in-pod user CLI symlink) all resolve on PATH from the
                # read-only worker ImageVolume (D121); its ``imagebuilder`` subdirectory follows
                # because the ``kaniko`` client cannot be shipped at that root.
                "name": "PATH",
                "value": (
                    f"{WORKER_BIN_DIR}:{WORKER_IMAGE_BUILDER_BIN_DIR}"
                    f":{home}/.local/bin:/usr/local/sbin:/usr/local/bin"
                    ":/usr/sbin:/usr/bin:/sbin:/bin"
                ),
            },
            {"name": "KUBECODER_ENVIRONMENT_ID", "value": env_id},
            {"name": "KUBECODER_ENV_JSON", "value": "/etc/kubecoder/env.json"},
            # The per-tool activation-wrapper map (D117/A2), delivered as the sibling
            # tool-activation.json key on the SAME env-config ConfigMap; a plain path pointer
            # paralleling KUBECODER_ENV_JSON (not a WorkerEnvConfig field). The worker's cexec reads
            # it to prepend a tool's activation wrapper to a remote command.
            {"name": "KUBECODER_TOOL_ACTIVATION_JSON", "value": TOOL_ACTIVATION_MOUNT_PATH},
            {"name": "KUBECODER_CONTROL_PORT", "value": str(CONTROL_PORT)},
            {"name": "KUBECODER_WORK_ROOT", "value": "/work"},
            # The tunnel's per-pod working copy; it seeds from / writes back to the shared
            # home itself, so there is no separate KUBECODER_TUNNEL_AUTH_DIR any more (D061).
            {"name": "VSCODE_CLI_DATA_DIR", "value": f"{home}/{VSCODE_DATA_DIRNAME}"},
            {"name": "VSCODE_CLI_USE_FILE_KEYCHAIN", "value": "1"},
            {"name": "VSCODE_CLI_DISABLE_KEYCHAIN_ENCRYPT", "value": "1"},
            self._secret_ref(
                "KUBECODER_CONTROL_TOKEN", naming.control_secret_name(env_id), "controlToken"
            ),
            # The per-env surface-① self-action bearer + the controller's in-cluster base URL, so an
            # in-pod client — the worker's ``kc`` CLI, the VS Code extension — can call surface ①
            # for its own env (slice 039, D102). The token is a secretKeyRef (the new Secret key);
            # the base URL is a plain config-sourced value.
            self._secret_ref(
                "KUBECODER_ENV_TOKEN", naming.control_secret_name(env_id), "selfActionToken"
            ),
            {"name": "KUBECODER_CONTROLLER_URL", "value": self._config.internal_base_url},
            *self._manual_env(),
        ]
        # Where the ``kaniko`` client finds the builder's socket (slice 140). OMITTED entirely when
        # the environment composes no builder — the client reads its ABSENCE as "this environment
        # has no image builder" and says so, rather than statting a path and guessing.
        if self._image_builder(manifest) is not None:
            env.append(
                {
                    "name": IMAGE_BUILDER_SOCKET_ENV_VAR,
                    "value": _exec_socket_paths(
                        IMAGE_BUILDER_CONTAINER_NAME,
                        self._config.storage.home_uid,
                        image_builder=True,
                    )[1],
                }
            )
        # The optional display name, delivered as a plain value var paralleling
        # KUBECODER_ENVIRONMENT_ID (slice 052, A2a). OMITTED entirely when unset — never an
        # empty-string value — so the worker leaves the runtime name file absent (CT-06).
        if name is not None:
            env.append({"name": "KUBECODER_ENVIRONMENT_NAME", "value": name})
        # Fleet reach (slice 213): the adapter's endpoint as a plain value and its static bearer by
        # reference. The bearer is on the dev container ONLY — Claude runs nowhere else, and no tool
        # or service sidecar carries either (D136); the endpoint alone also reaches the
        # policy-render init (``_policy_render_env``). The bearer is NOT a catalog key: it is the
        # adapter's own Secret, referenced by name, which resolves because env pods are composed
        # into the controller's own namespace. OMITTED entirely when the environment gets no fleet
        # reach, so the registration the worker writes can never reference a variable the pod lacks.
        fleet_adapter = self._fleet_admin(manifest)
        if fleet_adapter is not None:
            env.append({"name": FLEET_ADAPTER_URL_ENV, "value": fleet_adapter.url})
            env.append(
                self._secret_ref(
                    FLEET_ADAPTER_TOKEN_ENV_VAR,
                    fleet_adapter.secret_name,
                    FLEET_ADAPTER_SECRET_KEY,
                )
            )
        # GH_TOKEN by github level, projected from the catalog Secret (D031).
        catalog_key = GITHUB_CATALOG_KEY.get(manifest.capabilities.github)
        if catalog_key is not None:
            env.append(self._catalog_ref("GH_TOKEN", catalog_key))
        # The merged setup-wide + per-project plain env (D167): the profile's entries first, the
        # manifest's overriding by name and its own names unioned in. Both inputs are already
        # duplicate-free (the manifest by `Manifest._validate_env`, the profile by
        # `config.assert_profile_env_names`), so the dict needs no policy beyond that precedence.
        # A platform-owned name is refused at BOTH levels, so a user entry can never collide with
        # a platform entry above and this is a plain concatenation — no filtering, no ordering
        # trick. That is what breaks if either validation is ever weakened.
        merged: dict[str, str] = {entry.name: entry.value for entry in profile.env}
        merged.update((entry.name, entry.value) for entry in manifest.env)
        env.extend({"name": key, "value": value} for key, value in merged.items())
        # Disjoint from every name above and from each other: the platform and profile names, and a
        # name in both maps, are refused at load (`config.assert_deployment_env_names`) and the
        # manifest's are dropped by `_deployment_env` and `_deployment_secrets`.
        env.extend(
            {"name": key, "value": value} for key, value in self._deployment_env(manifest).items()
        )
        env.extend(self._catalog_ref(env_var, key) for env_var, key in deployment_secrets.items())
        # The manifest's named secrets: ENV_VAR -> catalog key (D031). The merged plain set is
        # inserted ABOVE this loop deliberately. An author may legally name the same variable in
        # both `env` and `secrets` — neither name is platform-owned and no rule forbids it (out of
        # scope by this slice's ruling) — so both entries reach the pod spec, and this ordering is
        # the one that leaves the `secretKeyRef` entry last rather than a plain value. Which entry
        # a kubelet then hands the process is Kubernetes' behaviour, not something composed here;
        # the choice made here is only about which of the two we put last.
        for env_var, catalog_name in manifest.secrets.items():
            env.append(self._catalog_ref(env_var, catalog_name))
        return env

    def _dev_mounts(
        self, manifest: Manifest, kubeconfigs: list[_KubeconfigProjection]
    ) -> list[dict[str, Any]]:
        # The dev container's base mounts (the two worker-delivery ImageVolumes, env-config, work,
        # the worker-private state dir, the /run/kubecoder emptyDir), then the shared home stack
        # every tool sidecar ALSO mounts (via _home_stack_mounts — the D117 parity seam), then the
        # shared /tmp + /run/user runtime mounts. The home stack reproduces the tail this list used
        # to inline, so the dev container's mounts stay functionally equivalent except the two
        # appended shared-runtime mounts (CT-01: append-only, nothing reordered).
        base = [
            # The worker ship image — its root IS the binaries directory — mounted read-only at
            # /opt/kubecoder/bin (D121). Explicit ``readOnly``: never written at runtime.
            {"name": WORKER_VOLUME_NAME, "mountPath": WORKER_BIN_DIR, "readOnly": True},
            # The vsix ship image at the ``share`` sibling the worker resolves off its own
            # executable (``../share/extension.vsix``, D095). DEV CONTAINER ONLY and ungated: no
            # tool sidecar runs the VS Code tunnel that installs it.
            {"name": VSIX_VOLUME_NAME, "mountPath": VSIX_MOUNT_PATH, "readOnly": True},
            {"name": "env-config", "mountPath": "/etc/kubecoder"},
            {"name": "work", "mountPath": WORK_MOUNT_PATH},
            # The worker's private state dir at a FIXED literal (D099 / slice 044); writable, no
            # subPath. The dev container is the only container that gets it. The hostPath carrying
            # the env-specific path is the ``state`` volume in _volumes.
            {"name": "state", "mountPath": "/var/lib/kubecoder-worker"},
            # A per-pod writable emptyDir at /run/kubecoder (slice 052), so the worker can create
            # /run/kubecoder/env-name (the dev container is non-root and /run is root-owned).
            # Writable here and ONLY here — the worker is the sole writer; tool-parity sidecars
            # mount the same volume read-only (_sidecar_parity_mounts, slice 119). No subPath.
            # The volume is in _volumes.
            {"name": RUN_KUBECODER_VOLUME_NAME, "mountPath": RUN_KUBECODER_MOUNT_PATH},
            # The managed policy the policy-render init wrote (D137), READ-ONLY: nothing in the dev
            # container may rewrite the policy its sessions run under. No subPath. The volume is in
            # _volumes.
            {
                "name": ETC_CLAUDE_CODE_VOLUME_NAME,
                "mountPath": ETC_CLAUDE_CODE_MOUNT_PATH,
                "readOnly": True,
            },
        ]
        return (
            base
            + self._home_stack_mounts(manifest, kubeconfigs)
            + self._shared_runtime_mounts()
            + self._shared_repo_mounts(manifest)
            + self._image_builder_socket_mount(manifest)
            + self._sshd_mount()
            + self._secret_files_mounts(manifest)
        )

    def _secret_files_mounts(self, manifest: Manifest) -> list[dict[str, Any]]:
        """The ``secretFiles`` directory, read-only, on the dev container and every tool-parity
        sidecar and nowhere else. Empty when the manifest lists no key."""
        if not manifest.secret_files:
            return []
        return [
            {
                "name": SECRET_FILES_VOLUME_NAME,
                "mountPath": SECRET_FILES_MOUNT_PATH,
                "readOnly": True,
            }
        ]

    def _sshd_mount(self) -> list[dict[str, Any]]:
        """The sshd tmpfs on the DEV container and nowhere else (slice 170) — where the worker
        renders ``sshd_config``, ``authorized_keys``, the host key and its certificate. Writable
        (the worker is the only writer), no subPath. Empty when the deployment does not enable the
        transport, so nothing about a composed pod changes on a deployment without it."""
        if not self._config.sshd.enabled:
            return []
        return [{"name": SSHD_VOLUME_NAME, "mountPath": SSHD_MOUNT_PATH}]

    def _image_builder_socket_mount(self, manifest: Manifest) -> list[dict[str, Any]]:
        """The image builder's socket emptyDir on the DEV container (slice 140) — the same volume
        the builder mounts at ``/kubecoderenvtools/var``, here at an ordinary ``/run`` literal of
        its own, which is what gates the nonstandard prefix to the builder. Without it the
        ``kaniko`` client cannot reach the daemon at all. Empty when the env composes no builder."""
        if self._image_builder(manifest) is None:
            return []
        return [
            {
                "name": _exec_socket_volume(IMAGE_BUILDER_CONTAINER_NAME),
                "mountPath": _image_builder_socket_dev_dir(IMAGE_BUILDER_CONTAINER_NAME),
            }
        ]

    def _shared_repo_mounts(self, manifest: Manifest) -> list[dict[str, Any]]:
        """Overmount each shared clone at ``/work/<path>`` (D122), over the per-env ``work``
        hostPath — the operator-chosen manifest ``path`` becomes visible as the project's ONE shared
        working tree. Carried by EVERY container class that mounts ``/work``: the dev container,
        each tool/toolchain parity sidecar, the samba share and a ``mountWork`` catalog service, in
        each case after that container's own ``/work`` mount, so the path resolves the checkout
        wherever ``/work`` is visible over the empty dir the per-env ``work`` volume holds there.
        The volume (hostPath ``<host>/<slug>/repos/<repo-slug>``) is added by :meth:`_volumes`; the
        clone is populated before the pod starts (CT-06)."""
        return [
            {"name": _shared_repo_volume(slug), "mountPath": shared_repo_mount_path(path)}
            for path, slug, _url, _ref in normalized_shared_repos(
                manifest, self._config.github.clone_host
            )
        ]

    def _home_stack_mounts(
        self, manifest: Manifest, kubeconfigs: list[_KubeconfigProjection]
    ) -> list[dict[str, Any]]:
        """The shared home base + its overlay stack, in the exact order the dev container mounts it,
        so BOTH the dev container and every tool/toolchain sidecar consume ONE definition (D117
        parity): the ``home`` base, the per-pod ``.local`` ImageVolume overlay, the per-pod
        ``HOME_OVERLAY_DIRS`` emptyDirs (``.kube``), the per-env persistent overlays
        (``persistent_overlay_dirs``), then the read-only per-file kubeconfig subPath projections —
        which land inside the ``.kube`` emptyDir emitted above them. A tool sidecar mounting this
        identical stack resolves the same ``HOME`` contents as the dev container. None of the
        overlays take a subPath (only the per-file kubeconfig mounts do)."""
        home = self._config.storage.home_path
        mounts: list[dict[str, Any]] = [{"name": HOME_VOLUME_NAME, "mountPath": home}]
        # Per-pod overlays on top of the shared home: ``.local`` (the local-home ImageVolume) then
        # ``HOME_OVERLAY_DIRS``'s emptyDirs — see _volumes for both. None take a subPath. ``.kube``
        # is emitted HERE, ahead of the kubeconfig projections below, because the kubelet mounts in
        # declaration order: the fresh emptyDir has to exist before the per-file mounts land in it.
        for dirname in (LOCAL_OVERLAY_DIRNAME, *HOME_OVERLAY_DIRS):
            mounts.append({"name": _overlay_volume(dirname), "mountPath": f"{home}/{dirname}"})
        # Per-env persistent overlays (hostPath, see _volumes), mounted at $HOME/<dir> over the
        # shared home. The volume name matches _volumes (single source of truth, D096/D115).
        for dirname in persistent_overlay_dirs(manifest, self._config):
            mounts.append({"name": _overlay_volume(dirname), "mountPath": f"{home}/{dirname}"})
        # Each kubeconfig is a read-only subPath mount landing its single Secret item as a file
        # at the exact ``~/.kube`` path (overlaying per-pod over the shared home, never persisted
        # into it) — projected by reference from the catalog (D085/D031), so extending it to a
        # tool sidecar is an additive read-only mount, not a new projection. The SAME list object
        # _volumes emits volumes from, so a mount never lacks its volume.
        for proj in kubeconfigs:
            mounts.append(
                {
                    "name": proj.volume_name,
                    "mountPath": proj.abs_path,
                    "subPath": proj.basename,
                    "readOnly": True,
                }
            )
        return mounts

    def _shared_runtime_mounts(self) -> list[dict[str, Any]]:
        """The shared ``/tmp`` + ``/run/user/<home_uid>`` emptyDir mounts the dev container and each
        tool sidecar carry (D117/A5), so a runtime socket / scratch file made in one is reachable
        from the other. Mounts only — no ``TMPDIR``/``XDG_RUNTIME_DIR`` env var (env propagation
        into a ``cexec`` session is the worker's mirror). No service sidecar gets either, and past
        those tool sidecars — ``initContainers`` entries themselves — the only init container to
        get one is the home-seed init, which mounts the shared ``/tmp`` aside to set its sticky
        bit."""
        uid = self._config.storage.home_uid
        return [
            {"name": SHARED_TMP_VOLUME, "mountPath": "/tmp"},
            {"name": RUN_USER_VOLUME, "mountPath": f"/run/user/{uid}"},
        ]

    def _volumes(
        self,
        env_id: str,
        manifest: Manifest,
        kubeconfigs: list[_KubeconfigProjection],
        images: Mapping[str, PinnedImage],
    ) -> tuple[list[dict[str, Any]], dict[str, str]]:
        """The pod's volumes, and for each image volume composed at a digest the reference its
        catalog entry wrote, by volume name."""
        host = self._config.storage.zfs_host_path
        # The env's nested storage root ``<host>/<slug>/envs/<hash>`` — the SAME layout derivation
        # storage provisions, so the pod's hostPaths and the provisioned dirs cannot drift (D122).
        env_root = f"{host}/{layout.env_rel_path(env_id)}"
        volumes = [
            # The worker ship image as a k8s ImageVolume (the kubelet distributes its root; D121),
            # mounted read-only at /opt/kubecoder/bin. The worker and vsix references are the app's
            # Build-Main pins, composed as written and never resolved to a digest. No ImageVolume or
            # container carries a pull policy of the controller's choosing — the reference, or a
            # catalog entry's own declaration, decides it — except the ``Always`` on a facility
            # reference no digest was found for (D274).
            {
                "name": WORKER_VOLUME_NAME,
                "image": {"reference": self._config.images.worker},
            },
            # The vsix ship image, a third ImageVolume carrying ``extension.vsix`` at its root and
            # nothing else (D095).
            {
                "name": VSIX_VOLUME_NAME,
                "image": {"reference": self._config.images.vsix},
            },
            {"name": "env-config", "configMap": {"name": naming.env_config_map_name(env_id)}},
            _host_path("work", f"{env_root}/work"),
            # The worker's private state dir, hostPath under <env-id>/state (D099 / slice 044).
            _host_path("state", f"{env_root}/state"),
            # A per-pod emptyDir for the worker's /run/kubecoder/env-name (slice 052), mounted
            # writable on the dev container (_dev_mounts) and read-only on every tool-parity
            # sidecar (_sidecar_parity_mounts, slice 119).
            {"name": RUN_KUBECODER_VOLUME_NAME, "emptyDir": {}},
            # A per-pod ephemeral emptyDir for the managed policy (D137), mounted at
            # ETC_CLAUDE_CODE_MOUNT_PATH writable on the policy-render init (_policy_render_init)
            # and read-only on the dev container (_dev_mounts). Per-pod + unshared, mirroring
            # run-kubecoder — the policy is per-env.
            {"name": ETC_CLAUDE_CODE_VOLUME_NAME, "emptyDir": {}},
            # Shared per-pod /tmp + /run/user/<uid> scratch (D117/A5), mounted into the dev
            # container AND every tool sidecar (see _shared_runtime_mounts). Plain emptyDirs — no
            # medium and no sizeLimit; ``emptyDir`` has no mode field either, so the shared /tmp's
            # sticky bit comes from the home-seed init's chmod (_home_seed_init), not from here.
            {"name": SHARED_TMP_VOLUME, "emptyDir": {}},
            {"name": RUN_USER_VOLUME, "emptyDir": {}},
            # The single shared ZFS home, mounted at /home/<user> on every env pod (D061).
            _host_path(HOME_VOLUME_NAME, self._config.storage.home_host_path),
        ]
        # The Samba /work sidecar's config (D139): one configMap volume serving both subPath mounts
        # (smb.conf + the make-users init script). defaultMode 0o755 makes the init script
        # executable (see SAMBA_CONFIG_MODE). Gated on the config block, like the sidecar itself.
        if self._config.samba is not None:
            volumes.append(
                {
                    "name": SAMBA_CONFIG_VOLUME,
                    "configMap": {
                        "name": self._config.samba.config_map,
                        "defaultMode": SAMBA_CONFIG_MODE,
                    },
                }
            )
        # The sshd tmpfs (slice 170): a ``medium: Memory`` emptyDir with an explicit cap, mounted on
        # the dev container ONLY (see _sshd_mount). Memory-backed and dev-only because the env's SSH
        # host private key is rendered into it — it must reach neither node disk nor the parity
        # sidecars that mount run-kubecoder read-only.
        if self._config.sshd.enabled:
            volumes.append(
                {
                    "name": SSHD_VOLUME_NAME,
                    "emptyDir": {"medium": "Memory", "sizeLimit": SSHD_VOLUME_SIZE_LIMIT},
                }
            )
        # The image builder's exec socket (slice 140). A dedicated emptyDir holding nothing else:
        # handing the builder the SHARED runtime emptyDir to get a socket would undo the mount-set
        # confinement that is this container's whole point. Reaches exactly two containers — the
        # builder that binds and the dev container that dials.
        if self._image_builder(manifest) is not None:
            volumes.append(
                {"name": _exec_socket_volume(IMAGE_BUILDER_CONTAINER_NAME), "emptyDir": {}}
            )
        # Each enabled service with a data path hostPath-mounts its env data dir so the
        # service's data outlives a pod restart/stop-start (R9 layout; D029). That dir sits under
        # the ``sidecars/`` level (D096) and is named by the service's CATALOG KEY — the same name
        # ``environment_service._service_subfolders`` provisions the dir under. Nothing structural
        # ties the two together since the shared ``subfolder`` field went (slice 159): each derives
        # the name itself, and a test on each side pins it. The in-container mount path
        # (``service.data_path``, set in _service_sidecar) is unchanged.
        for name, _ in normalized_services(manifest):
            service = self._config.services[name]
            if service.data_path:
                volumes.append(
                    _host_path(
                        _svc_volume(name),
                        f"{env_root}/{SIDECARS_SUBDIR}/{name}",
                    )
                )
        # ``.local`` is a k8s ImageVolume mounting the local-home image's root (the kubelet
        # distributes it), a facility image (D274).
        local_home = {"reference": self._config.images.local_home}
        local_home_volume = _overlay_volume(LOCAL_OVERLAY_DIRNAME)
        written = _pin_image(local_home, "reference", "pullPolicy", images)
        catalog_image_volumes = {} if written is None else {local_home_volume: written}
        volumes.append({"name": local_home_volume, "image": local_home})
        # Per-pod emptyDir home overlays (``.kube``): ephemeral, so nothing under them survives a
        # restart or reaches the shared home, and writable by the env uid under the pod's fsGroup.
        for dirname in HOME_OVERLAY_DIRS:
            volumes.append({"name": _overlay_volume(dirname), "emptyDir": {}})
        # Per-env persistent overlays: a durable hostPath under ``<env-id>/home/<dir>`` (not an
        # emptyDir, not the shared home), so caches/server trees survive a pod restart (D096).
        # Same list ``storage.ensure_env`` provisions + chowns, so the dirs match (single source).
        for dirname in persistent_overlay_dirs(manifest, self._config):
            volumes.append(_host_path(_overlay_volume(dirname), f"{env_root}/home/{dirname}"))
        # Per-file kubeconfig Secret volumes, each selecting exactly its catalog key from the
        # catalog Secret (NOT optional → a missing key fails the pod loud, D-A2/D031 — which is
        # why the list is empty for a pod composed against no catalog at all). The SAME list object
        # _home_stack_mounts mounts from, so a volume never lacks its subPath mount (D085).
        for proj in kubeconfigs:
            volumes.append(
                {
                    "name": proj.volume_name,
                    "secret": {
                        "secretName": self._catalog_secret_name,
                        "items": [{"key": proj.catalog_key, "path": proj.basename}],
                    },
                }
            )
        # Shared-repo hostPath volumes (D122): each shared extra mounts the project's ONE clone at
        # ``<host>/<slug>/repos/<repo-slug>`` (sibling of envs/, NOT under this env's work/) at
        # /work/<path> in every container that mounts /work (see _shared_repo_mounts), overmounting
        # the per-env work volume. The name is ``sharedrepo-<repo-slug>``. Same layout derivation as
        # storage.shared_repo_dir, so the mount source is exactly what the controller cloned (m4).
        for _path, slug, _url, _ref in normalized_shared_repos(
            manifest, self._config.github.clone_host
        ):
            volumes.append(
                _host_path(
                    _shared_repo_volume(slug),
                    f"{host}/{layout.shared_repo_rel_path(env_id, slug)}",
                )
            )
        # The ``secretFiles`` keys (SECRET_FILES_VOLUME_NAME). Not optional, like the kubeconfig
        # volumes: ``validate_catalog_names`` has refused any key the catalog does not hold, and the
        # recovery floor lists none.
        if manifest.secret_files:
            volumes.append(
                {
                    "name": SECRET_FILES_VOLUME_NAME,
                    "secret": {
                        "secretName": self._catalog_secret_name,
                        "items": [{"key": key, "path": key} for key in manifest.secret_files],
                        "defaultMode": SECRET_FILES_MODE,
                    },
                }
            )
        # One ``medium: Memory`` emptyDir per tool/toolchain that declares ``shm_size`` (D117),
        # mounted at /dev/shm on ONLY that sidecar (see _sidecar_parity_mounts). Additive + pod-
        # lifetime; no filtered view drives a delete.
        volumes.extend(self._shm_volumes(manifest))
        return volumes, catalog_image_volumes

    def _shm_volumes(self, manifest: Manifest) -> list[dict[str, Any]]:
        """One ``medium: Memory`` emptyDir per tool/toolchain that declares ``shm_size`` (D117),
        named ``shm-<container>`` with the declared ``sizeLimit``. Inline ``ManifestTool`` keyed by
        ``.name``, toolchain by selector ``.use``; a no-shm tool contributes nothing (the kubelet's
        64 MB ``/dev/shm`` default stands). The ``shm-`` prefix over already-unique container names
        keeps the name disjoint from every other pod volume."""
        return [
            {
                "name": _shm_volume(entry.name),
                "emptyDir": {"medium": "Memory", "sizeLimit": entry.shm_size},
            }
            for entry in _tool_parity_entries(manifest, self._config)
            if entry.shm_size is not None
        ]

    def _policy_render_init(self, manifest: Manifest, profile: ProfileConfig) -> dict[str, Any]:
        """Render the managed policy into its emptyDir, once per pod start, before the dev
        container exists (D137).

        A REGULAR init container, never a native sidecar: it has exited when the dev container
        starts, so the one writable mount of the volume belongs to no running container. It runs
        the worker's ``renderpolicy`` mode off the worker ImageVolume in the dev container's image,
        as the pod-level env uid — no ``securityContext`` — under which ``fsGroup`` makes the
        emptyDir writable. The mode exits 0 whether or not the render succeeded and records the
        outcome in the volume, where the worker's ``render-claude-md`` step reads it; a pod whose
        render failed still starts its dev container.

        Its inputs are closed at the ``env-config`` ConfigMap and :meth:`_policy_render_env`: no
        Secret-backed value, no home stack, no ``/work``."""
        return {
            "name": POLICY_RENDER_NAME,
            "image": profile.main_container["image"],
            # It runs the dev container's image, so it pulls it under the same declared policy.
            **(
                {"imagePullPolicy": profile.main_container["imagePullPolicy"]}
                if "imagePullPolicy" in profile.main_container
                else {}
            ),
            "command": [POLICY_RENDER_BINARY],
            "env": self._policy_render_env(manifest),
            "volumeMounts": [
                {"name": WORKER_VOLUME_NAME, "mountPath": WORKER_BIN_DIR, "readOnly": True},
                {"name": "env-config", "mountPath": "/etc/kubecoder", "readOnly": True},
                {"name": ETC_CLAUDE_CODE_VOLUME_NAME, "mountPath": ETC_CLAUDE_CODE_MOUNT_PATH},
            ],
        }

    def _manual_env(self) -> list[dict[str, Any]]:
        """The operator manual's address, as it stands when the pod is composed. No variable while
        KubeCoder has no address of its own: its readers take the absence as "no pointer"."""
        url = self._own_address.manual_url
        return [{"name": "KUBECODER_MANUAL_URL", "value": url}] if url is not None else []

    def _policy_render_env(self, manifest: Manifest) -> list[dict[str, Any]]:
        """The pod variables the render reads, each the value the dev container carries under the
        same name: the manual's address and, in an environment with fleet reach, the adapter's
        endpoint — which the render writes into the registration. The adapter's bearer is not
        among them: the registration names its variable, and only ``claude`` expands it."""
        env = self._manual_env()
        fleet_adapter = self._fleet_admin(manifest)
        if fleet_adapter is not None:
            env.append({"name": FLEET_ADAPTER_URL_ENV, "value": fleet_adapter.url})
        return env

    def _home_seed_init(self, profile: ProfileConfig) -> dict[str, Any]:
        """Seed the three shell dotfiles from the **image's** home into the shared home once
        (D116), and set the sticky bit on the shared ``/tmp``.

        Runs the dev image but does **not** mount the shared home over ``/home/<user>`` — it is
        mounted aside at ``/shared-home`` — so the image's originals aren't shadowed. Copies each of
        ``.bashrc``/``.profile``/``.bash_logout`` into the shared home **only when the shared home
        does not already have that file**, so a user-edited dotfile is never clobbered (the old
        ``cp -a`` overwrote every start; that is what makes slice 052's prompt snippet durable). No
        overlay-copy step: no home overlay is image-seeded — the per-pod ``HOME_OVERLAY_DIRS``
        emptyDirs start empty by design and ``.local`` arrives as an ImageVolume.

        The shared ``/tmp`` emptyDir is mounted aside at ``/shared-tmp`` for the ``chmod a+t``:
        Claude Code refuses to bind its uds-messaging socket directory under a world-writable
        parent that lacks the sticky bit. ``a+t`` adds that one bit and leaves the rest of the mode
        alone, so ``fsGroup``'s setgid survives (2777 -> 3777). ``emptyDir`` has no mode field and
        the env uid cannot chmod the root-owned mount root, so a root init container is the only
        place this can be done.

        Runs as root so ``cp -a`` can preserve times/ownership onto the shared-home mountpoint; the
        copied files keep the image's ownership (uid 1000)."""
        home = self._config.storage.home_path
        dotfiles = " ".join(HOME_DOTFILES)
        script = (
            "set -eu\n"
            f'chmod a+t "{_SHARED_TMP_STAGE}"\n'
            f"for f in {dotfiles}; do\n"
            f'  if [ -f "{home}/$f" ] && [ ! -f "{_SHARED_HOME_STAGE}/$f" ]; then\n'
            f'    cp -a "{home}/$f" "{_SHARED_HOME_STAGE}/$f"\n'
            "  fi\n"
            "done\n"
        )
        return {
            "name": HOME_SEED_NAME,
            "image": profile.main_container["image"],
            # It runs the dev container's image, so it pulls it under the same declared policy.
            **(
                {"imagePullPolicy": profile.main_container["imagePullPolicy"]}
                if "imagePullPolicy" in profile.main_container
                else {}
            ),
            # Run as root so `cp -a` can preserve times/ownership onto the shared-home mountpoint
            # (uid 1000 can't utime it → "Operation not permitted"). The copied files keep the
            # image's ownership (uid 1000), so the main container still owns them.
            "securityContext": {"runAsUser": 0},
            "command": ["sh", "-c", script],
            "volumeMounts": [
                {"name": HOME_VOLUME_NAME, "mountPath": _SHARED_HOME_STAGE},
                {"name": SHARED_TMP_VOLUME, "mountPath": _SHARED_TMP_STAGE},
            ],
        }

    def _service_sidecar(
        self,
        env_id: str,
        manifest: Manifest,
        name: str,
        resources: dict[str, Any] | None,
    ) -> dict[str, Any]:
        """A selected catalog service as a native sidecar: the raw catalog ``container`` kept
        verbatim but for what is composed onto it — ``/work`` when the entry sets ``mountWork``,
        its data mount, ``KUBECODER_ENVIRONMENT_ID`` and its declared catalog secrets. Nothing else
        of tool parity: no home stack, ``HOME``, token, ``envFrom``, shared ``/tmp``/``/run/user``,
        ``/run/kubecoder``, ``/dev/shm`` or exec daemon. A selector's own ``resources`` is laid
        over the catalog's as a toolchain selector's is (:func:`_overlay_resources`). Inherits the
        pod-level uid unless the catalog container sets its own ``securityContext``."""
        service = self._config.services[name]
        container = dict(service.container)
        container.setdefault("name", name)
        if resources is not None:
            container["resources"] = _overlay_resources(container.get("resources"), resources)
        container["restartPolicy"] = "Always"  # native sidecar
        mounts = list(container.get("volumeMounts") or [])
        if service.mount_work:
            # Samba's /work-only shape: /work read-write, then each shared clone overmounted at
            # /work/<path> after the work mount it lands in.
            mounts.append({"name": "work", "mountPath": WORK_MOUNT_PATH})
            mounts += self._shared_repo_mounts(manifest)
        # Persist the service's data on the env's ZFS subfolder (the volume is added by
        # ``_volumes``).
        if service.data_path:
            mounts.append({"name": _svc_volume(name), "mountPath": service.data_path})
        if mounts:
            container["volumeMounts"] = mounts
        # The env id first, then the catalog's own ``env``, then the declared catalog secrets. No
        # catalog name can collide with the env id: a ``KUBECODER_`` name in either is refused at
        # startup (``config.assert_service_secret_env_names``). Every secret key is known present,
        # because a service declaring one the catalog lacks refused the environment in
        # ``validate_catalog_names`` before composition reached here.
        container["env"] = [
            {"name": "KUBECODER_ENVIRONMENT_ID", "value": env_id},
            *(container.get("env") or []),
            *(self._catalog_ref(env_var, key) for env_var, key in service.secrets.items()),
        ]
        return container

    def _samba_sidecar(self, manifest: Manifest) -> dict[str, Any]:
        """The Samba ``/work`` sidecar (D139) — a native sidecar (init container with
        ``restartPolicy: Always``) composed only when ``config.samba`` is set (the caller gates it).

        Runs as **root** (``runAsUser: 0`` overrides the pod-level env uid: ``smbd`` binds the
        privileged port 445 and the init script runs ``useradd``/``smbpasswd``), exposes 445 named
        ``samba``, and projects the dedicated single-key credential Secret **by reference** via
        ``envFrom`` (D031 — never copied; it cannot over-project because that Secret holds only the
        one credential key). Its mount set is closed at ``/work`` read-write, each shared repo's
        overmount inside it (so the share resolves the same checkout the dev container does), and
        the chart ConfigMap's two subPath files — NO home stack, NO ``.local``/kubeconfig, NO
        catalog secret, NO shared ``/tmp``//run/user, NO ``state``/``worker``/``env-config``, and
        NO ``env`` list. That ``/work``-only isolation is what structurally confines an ``smbd``
        compromise (CT-01).
        ``resources`` comes straight from config (limits-only; startup-guarded) — the pod-level
        :func:`_zero_memory_request` pass then books its memory request at 0, like every other
        composed container (D124)."""
        samba = self._config.samba
        assert samba is not None  # gated by the caller (config.samba is not None)
        return {
            "name": SAMBA_CONTAINER_NAME,
            "image": samba.image,
            "restartPolicy": "Always",  # native sidecar
            # Override the pod-level env uid: smbd binds the privileged 445 and the init script runs
            # useradd/smbpasswd (mirrors _home_seed_init's runAsUser:0 override precedent).
            "securityContext": {"runAsUser": 0},
            "ports": [{"containerPort": SAMBA_PORT, "name": SAMBA_PORT_NAME}],
            # The dedicated samba-only credential Secret, projected by reference (D031). No `env`
            # list: the init script reads PASSWORD_<user> from this envFrom (chart-side key).
            "envFrom": [{"secretRef": {"name": samba.credential_secret}}],
            "volumeMounts": [
                # /work read-write (no readOnly key) — the ONLY env data samba shares.
                {"name": "work", "mountPath": WORK_MOUNT_PATH},
                # Each shared clone overmounted at /work/<path>, after the work mount it lands in.
                *self._shared_repo_mounts(manifest),
                # smb.conf + the make-users init script, subPath-mounted read-only from the single
                # samba-config configMap volume (defaultMode 0o755 makes the script executable).
                {
                    "name": SAMBA_CONFIG_VOLUME,
                    "mountPath": SAMBA_SMB_CONF_PATH,
                    "subPath": SAMBA_SMB_CONF_KEY,
                    "readOnly": True,
                },
                {
                    "name": SAMBA_CONFIG_VOLUME,
                    "mountPath": f"{SAMBA_INIT_DIR}/{SAMBA_INIT_SCRIPT_KEY}",
                    "subPath": SAMBA_INIT_SCRIPT_KEY,
                    "readOnly": True,
                },
            ],
            "resources": samba.resources,
        }

    def _image_builder(self, manifest: Manifest) -> ImageBuilderConfig | None:
        """The builder config for this environment, or ``None`` when it composes no builder — the
        ONE gate every image-builder site reads (the sidecar, the socket volume, the dev-container
        mount + env var, the reserved name, the worker's guidance flag). Both halves must hold: the
        chart block says the deployment can build, the manifest key says this environment does.
        Either alone is the same "no image builder" story as neither."""
        return self._config.kaniko if manifest.image_builder else None

    def _fleet_admin(self, manifest: Manifest) -> FleetAdapter | None:
        """The north MCP adapter this environment is composed against, or ``None`` when it gets
        none — the ONE gate every ``fleetAdmin`` site reads (the dev container's two variables and
        the worker's registration flag), on :meth:`_image_builder`'s footing. Both halves must
        hold: the deployment was handed an endpoint and a bearer reference, and the manifest key
        says this environment wants fleet reach. Either alone is the same "no fleet reach" story
        as neither — the deployment-side gap additionally warns (``store``), because the
        environment's own file is right."""
        return self._fleet_adapter if manifest.capabilities.fleet_admin else None

    def _image_builder_sidecar(self, builder: ImageBuilderConfig) -> dict[str, Any]:
        """The image-builder sidecar (slice 140) — a native sidecar (init container with
        ``restartPolicy: Always``) composed only when :meth:`_image_builder` resolves (the caller
        gates it), running the worker's ``kanikod`` build daemon out of the read-only ImageVolume.

        Runs as **root** (``runAsUser: 0`` overrides the pod-level env uid: kaniko's executor
        unpacks image layers into its own root filesystem). Its mount set is closed at TWO volumes —
        the worker ImageVolume, where the daemon binary comes from, and the dedicated socket
        emptyDir the dev container also mounts — and the absence of everything else is the
        requirement, not an omission: NO ``/work`` at any path, no home stack, no kubeconfig, no
        catalog secret, no shared ``/tmp``//run/user, no ``/dev/shm``, no ``env`` list. Nothing of
        the environment is in this container's mount namespace, so no ``RUN`` step can reach it.

        ``workingDir`` is pinned to the socket mount, and that is not cosmetic: unpinned, the daemon
        inherits the kaniko image's WORKDIR on the ephemeral root filesystem, which the executor's
        ``--cleanup`` deletes between builds — after which every later spawn fails. A mount path
        survives that pass (kaniko ignore-lists every path it reads out of ``/proc/self/mountinfo``)
        and ``/kaniko`` deliberately does not serve: kaniko writes its own ``Dockerfile`` there on
        every build.

        The executor flags ride as trailing argv on the daemon's own command line (R12), so no flag
        name lives in Go and a flag change is a chart change. ``resources`` comes straight from
        config (limits-only; startup-guarded) — the pod-level :func:`_zero_memory_request` pass then
        books its memory request at 0, like every other composed container (D124)."""
        return {
            "name": IMAGE_BUILDER_CONTAINER_NAME,
            "image": builder.image,
            "restartPolicy": "Always",  # native sidecar
            "securityContext": {"runAsUser": 0},
            "command": [
                *_exec_daemon_command(
                    IMAGE_BUILDER_DAEMON_BINARY,
                    _exec_socket_paths(
                        IMAGE_BUILDER_CONTAINER_NAME,
                        self._config.storage.home_uid,
                        image_builder=True,
                    )[0],
                ),
                *builder.executor_flags,
            ],
            "workingDir": IMAGE_BUILDER_SOCKET_DIR,
            "volumeMounts": [
                {
                    "name": WORKER_VOLUME_NAME,
                    "mountPath": IMAGE_BUILDER_WORKER_MOUNT_PATH,
                    "readOnly": True,
                },
                {
                    "name": _exec_socket_volume(IMAGE_BUILDER_CONTAINER_NAME),
                    "mountPath": IMAGE_BUILDER_SOCKET_DIR,
                },
            ],
            "resources": builder.resources,
        }

    def _sidecar_parity_mounts(
        self,
        manifest: Manifest,
        name: str,
        shm_size: str | None,
        kubeconfigs: list[_KubeconfigProjection],
    ) -> list[dict[str, Any]]:
        """The tool-container parity mount stack every tool/toolchain sidecar carries (D117):
        ``/work``, the ``/run/kubecoder`` worker-scratch emptyDir read-only (slice 119 — the same
        per-pod volume the dev container mounts writable, so the worker-maintained
        ``/run/kubecoder/env-name`` file (D113) is readable in-tool and live on a rename), the
        shared home stack (``_home_stack_mounts`` — the identical stack the dev container mounts),
        the shared ``/tmp`` + ``/run/user`` runtime mounts, each shared repo's ``/work/<path>``
        overmount (``_shared_repo_mounts`` — so a ``cexec`` into the sidecar reads the same checkout
        the dev container does, not the empty dir under it), the ``secretFiles`` directory
        (``_secret_files_mounts``), and — when the tool/toolchain declares
        ``shm_size`` — its own ``/dev/shm`` Memory emptyDir. A tool sidecar mounting these resolves
        the same identity, ``HOME``, home contents, and ``/tmp`` + socket namespace as the dev
        container, differing only by the image's binaries. Since slice 125 it also mounts the worker
        ship ImageVolume at the SAME ``/opt/kubecoder/bin`` the dev container uses (D121) — that is
        where the exec daemon it runs as its container command comes from, and since slice 169 the
        ``env-config`` ConfigMap at the SAME ``/etc/kubecoder``, so the per-tool activation map and
        ``env.json`` are readable from inside a sidecar — without the map a ``cexec`` issued there
        cannot resolve a target. The remaining dev-container-exclusive mounts (``state``,
        ``/etc/claude-code``, the vsix ImageVolume) are NOT here."""
        mounts: list[dict[str, Any]] = [
            # The worker ship image, read-only at the same path the dev container mounts it: the
            # sidecar's container command is EXEC_DAEMON_BINARY out of this volume.
            {"name": WORKER_VOLUME_NAME, "mountPath": WORKER_BIN_DIR, "readOnly": True},
            # The env-config ConfigMap at the same path the dev container mounts it. The path is
            # what makes it readable: a sidecar carries neither pointer var (_tool_sidecar_env),
            # and the worker falls back to /etc/kubecoder for env.json and tool-activation.json.
            {"name": "env-config", "mountPath": "/etc/kubecoder"},
            {"name": "work", "mountPath": WORK_MOUNT_PATH},
            # The same per-pod emptyDir the dev container mounts writable — read-only here, so
            # the dev container's worker stays the sole writer of /run/kubecoder/env-name. No
            # subPath: the file must be able to be absent (no display name set → the worker
            # removes it; readers fall back to the hostname, D113).
            {
                "name": RUN_KUBECODER_VOLUME_NAME,
                "mountPath": RUN_KUBECODER_MOUNT_PATH,
                "readOnly": True,
            },
        ]
        mounts += self._home_stack_mounts(manifest, kubeconfigs)
        mounts += self._shared_runtime_mounts()
        mounts += self._shared_repo_mounts(manifest)
        mounts += self._secret_files_mounts(manifest)
        if shm_size is not None:
            mounts.append({"name": _shm_volume(name), "mountPath": "/dev/shm"})
        return mounts

    def _tool_sidecar_env(
        self, env_id: str, tool_name: str, declared: list[dict[str, Any]]
    ) -> list[dict[str, Any]]:
        """The controller's authoritative env for a tool sidecar (D117, slice 088): the parity
        ``HOME`` plus the seven-member ``KUBECODER_*`` platform block, prepended to the sidecar's
        declared env with every same-named author entry dropped — the controller's always wins and
        there is no duplicate. ``declared`` is a list of raw ``{name, ...}`` env dicts — an inline
        ``ManifestToolEnv`` re-emitted as ``{name, value}``, or a toolchain's raw
        ``container['env']`` passed through VERBATIM (any out-of-block ``valueFrom`` preserved).

        The block mirrors ``_dev_env``: the four plain vars carry the same values the dev container
        gets, the two token refs are the SAME control-Secret ``secretKeyRef``s (the kubelet resolves
        them — no value is copied anywhere), and ``KUBECODER_TOOL_NAME`` is the sidecar's own
        container name (no dev-container counterpart).
        Every member is UNCONDITIONAL — the override set equals the emitted set for every env, so an
        author-declared block name can never survive into the pod spec through a sometimes-absent
        member (the slice-088 plan-review hole).

        NOT projected, deliberately: ``KUBECODER_ENV_JSON`` / ``KUBECODER_TOOL_ACTIVATION_JSON``
        (the worker falls back to their ``/etc/kubecoder`` paths when unset, and the sidecar mounts
        ``env-config`` there through the parity stack),
        ``KUBECODER_ENVIRONMENT_NAME`` (stale by construction — baked into the pod spec, it can
        never learn a rename; the live name is the worker-maintained /run/kubecoder/env-name
        file, which the sidecar mounts read-only via the parity stack (slice 119)) and
        ``KUBECODER_MANUAL_URL`` (dev-container only — the ``kc`` help footer it feeds is omitted
        when the variable is absent)."""
        control_secret = naming.control_secret_name(env_id)
        block: list[dict[str, Any]] = [
            {"name": "HOME", "value": self._config.storage.home_path},
            {"name": "KUBECODER_ENVIRONMENT_ID", "value": env_id},
            {"name": "KUBECODER_CONTROL_PORT", "value": str(CONTROL_PORT)},
            {"name": "KUBECODER_WORK_ROOT", "value": "/work"},
            {"name": "KUBECODER_TOOL_NAME", "value": tool_name},
            self._secret_ref("KUBECODER_CONTROL_TOKEN", control_secret, "controlToken"),
            self._secret_ref("KUBECODER_ENV_TOKEN", control_secret, "selfActionToken"),
            {"name": "KUBECODER_CONTROLLER_URL", "value": self._config.internal_base_url},
        ]
        owned = {entry["name"] for entry in block}
        kept = [e for e in declared if e.get("name") not in owned]
        return [*block, *kept]

    def _tool_sidecar(
        self,
        env_id: str,
        manifest: Manifest,
        tool: ManifestTool,
        kubeconfigs: list[_KubeconfigProjection],
    ) -> dict[str, Any]:
        """A manifest-declared inline tool as a native sidecar (D078): an init container with
        ``restartPolicy: Always`` whose name is the tool name. It now mounts the full tool-container
        parity stack (D117 — the worker ImageVolume + ``/work`` + read-only ``/run/kubecoder`` + the
        dev container's home stack + shared ``/tmp`` + ``/run/user`` + an optional ``/dev/shm``, via
        ``_sidecar_parity_mounts``) and carries the
        controller's authoritative env (``HOME`` + the platform block, ``_tool_sidecar_env``) merged
        with any declared env, so a ``cexec`` into it looks like the dev container. It inherits the
        env uid/gid/fsGroup from the pod-level securityContext (no per-container ``runAsUser``). The
        **command is the controller's**, not the author's (slice 125): the exec daemon bound to this
        container's socket, which is both what makes it reachable by ``cexec`` and what holds it
        open. The required ``resources.limits.memory`` was enforced by the contract model, so it
        passes through verbatim. ``workingDir`` is emitted only when present; ``env`` is always
        present (at least the controller's block)."""
        container: dict[str, Any] = {
            "name": tool.name,
            "image": tool.image,
            "command": _exec_daemon_command(
                EXEC_DAEMON_BINARY,
                _exec_socket_paths(tool.name, self._config.storage.home_uid, image_builder=False)[
                    0
                ],
            ),
            "resources": tool.resources,
            "restartPolicy": "Always",  # native sidecar
            "volumeMounts": self._sidecar_parity_mounts(
                manifest, tool.name, tool.shm_size, kubeconfigs
            ),
            "env": self._tool_sidecar_env(
                env_id, tool.name, [{"name": e.name, "value": e.value} for e in tool.env]
            ),
        }
        if tool.working_dir is not None:
            container["workingDir"] = tool.working_dir
        self._confine(container)
        return container

    def _toolchain_sidecar(
        self,
        env_id: str,
        manifest: Manifest,
        selector: ToolchainSelector,
        toolchain: ToolchainConfig,
        kubeconfigs: list[_KubeconfigProjection],
    ) -> dict[str, Any]:
        """A selected catalog toolchain as a native sidecar (D115), composed like
        ``_service_sidecar`` (NOT routed through the typed ``_tool_sidecar``): copy the raw
        ``container`` dict → overwrite ``name`` with the catalog name → set ``restartPolicy:
        Always`` → set the exec-daemon ``command`` → PREPEND any ``volumeMounts`` the raw dict
        declared to the SAME tool-container parity stack an inline tool gets (D117), and merge the
        controller's authoritative env (``HOME`` + the platform block, ``_tool_sidecar_env``) onto
        the raw dict's env. The raw dict carries ``image``/``env``/``resources`` verbatim; it cannot
        carry ``command``/``args`` at all (config.assert_memory_limits refuses such a catalog at
        startup), so the composed daemon argv is the only command in play. A selector's own
        ``resources`` is laid over the catalog's, ``limits`` and ``requests`` key by key, so a key
        the selector leaves out (a catalog cpu limit) keeps the catalog value. Inherits the
        pod-level uid (no per-container ``runAsUser``)."""
        name = selector.use
        container = dict(toolchain.container)
        container["name"] = name  # overwrite — the raw dict may omit/differ
        if selector.resources is not None:
            container["resources"] = _overlay_resources(
                container.get("resources"), selector.resources
            )
        container["restartPolicy"] = "Always"  # native sidecar
        container["command"] = _exec_daemon_command(
            EXEC_DAEMON_BINARY,
            _exec_socket_paths(name, self._config.storage.home_uid, image_builder=False)[0],
        )
        # Keep today's ordering: the raw dict's declared volumeMounts stay PREPENDED to the parity
        # stack (the parity tests compare a name→path map, so order is not load-bearing).
        container["volumeMounts"] = list(container.get("volumeMounts", [])) + (
            self._sidecar_parity_mounts(manifest, name, toolchain.shm_size, kubeconfigs)
        )
        container["env"] = self._tool_sidecar_env(env_id, name, list(container.get("env", [])))
        self._confine(container)
        return container

    # --- placement ---------------------------------------------------------------------

    def _affinity(self) -> dict[str, Any]:
        """The required node affinity: the configured labels, or the controller's own node where the
        placement is empty — the node ``CapacityService.target_node`` admits on. That one is matched
        by the node object's name, so it needs no label, and through the scheduler rather than by
        ``spec.nodeName``, so a cordon and a taint hold as they do for a labelled placement."""
        labels = self._config.placement.node_affinity
        term: dict[str, Any]
        if labels:
            term = {
                "matchExpressions": [
                    {"key": a.key, "operator": "In", "values": [a.value]} for a in labels
                ]
            }
        elif self._node_name:
            term = {
                "matchFields": [
                    {"key": "metadata.name", "operator": "In", "values": [self._node_name]}
                ]
            }
        else:
            raise unknown_node_problem()
        return {
            "nodeAffinity": {
                "requiredDuringSchedulingIgnoredDuringExecution": {"nodeSelectorTerms": [term]}
            }
        }

    def _tolerations(self) -> list[dict[str, Any]]:
        return [t.model_dump(exclude_none=True) for t in self._config.placement.tolerations]

    # --- helpers -----------------------------------------------------------------------

    def _kubeconfig_projections(
        self, manifest: Manifest, catalog_names: frozenset[str]
    ) -> list[_KubeconfigProjection]:
        """The kubeconfig files to project for this env: one per ``config.kubeconfigs`` entry whose
        grant is in effect for this env — each one **only if the composition's catalog-name set
        offers its key**. Resolved ONCE per compose (:meth:`compose`) and handed to the volume
        builder, to every mount builder, and to the worker input, so a volume always has its
        matching subPath mount, and the worker is told about exactly the files the pod carries
        (D085).

        The grant resolution is D085's two-level one, unchanged: an entry with no ``grant`` is
        projected for every env; an entry behind a named grant takes the manifest's tri-state
        capability when the env authored it (explicit true OR false), else that grant's
        deployment default.

        Each lands inside the per-pod ``KUBE_OVERLAY_DIRNAME`` emptyDir the home stack mounts
        first, so the dir's file set equals the projected set on every start — the file for an
        ungranted cluster is absent, not a zero-byte stub.

        The catalog-key gate is what makes the RECOVERY floor composable (slice 151, R3): these
        volumes are plain non-``optional`` Secret volumes selecting a key out of the catalog
        Secret, and an unreadable catalog is one of the faults that routes an env INTO recovery — so
        a floor that projected them would be created and then held in ``ContainerCreating`` forever
        by the kubelet's failed mount, in exactly the case the floor exists for.
        :meth:`compose_recovery` composes against an empty set and mounts no kubeconfig at all.
        For the two live resolutions (:meth:`catalog_names`, at the bring-up and restart seams) the
        set always contains every configured entry's key (:func:`required_catalog_keys`) — a catalog
        missing one raises rather than answering — so the gate changes nothing there."""
        home = self._config.storage.home_path
        kube = f"{home}/{KUBE_OVERLAY_DIRNAME}"
        grants = manifest.capabilities.grants
        projections = []
        for entry in self._config.kubeconfigs:
            if entry.grant is not None and not grants.get(entry.grant.name, entry.grant.default):
                continue
            if entry.catalog_key not in catalog_names:
                continue
            projections.append(
                _KubeconfigProjection(
                    catalog_key=entry.catalog_key,
                    abs_path=f"{kube}/{entry.file}",
                    basename=entry.file,
                    volume_name=entry.catalog_key,
                    description=entry.description,
                )
            )
        return projections

    def _deployment_env(self, manifest: Manifest) -> dict[str, str]:
        """The deployment-wide plain values (``config.env``) this env's dev container receives:
        every entry, minus a name the repo's manifest declares itself — in plain ``env`` or in
        ``secrets`` — whose declaration wins for its own env.

        No catalog-key gate, unlike :meth:`_deployment_secrets`: a plain value references no key of
        the catalog Secret, so the recovery floor carries these entries like a live pod does."""
        repo_names = set(manifest.secrets) | {entry.name for entry in manifest.env}
        return {
            env_var: value
            for env_var, value in self._config.env.items()
            if env_var not in repo_names
        }

    def _deployment_secrets(
        self, manifest: Manifest, catalog_names: frozenset[str]
    ) -> dict[str, str]:
        """The deployment-wide catalog secrets (``config.secrets``) this env's dev container
        receives: every entry, minus a name the repo's manifest declares itself — in ``secrets`` or
        in plain ``env`` — whose declaration wins for its own env, and minus a key the
        composition's catalog-name set does not offer.

        The catalog-key gate is :meth:`_kubeconfig_projections`' and exists for the same floor:
        :meth:`compose_recovery` composes against an empty set, so the recovery pod references no
        catalog key. The live resolutions always hold every key (:func:`required_catalog_keys`), so
        the gate drops nothing there."""
        repo_names = set(manifest.secrets) | {entry.name for entry in manifest.env}
        return {
            env_var: key
            for env_var, key in self._config.secrets.items()
            if env_var not in repo_names and key in catalog_names
        }

    def _meta(self, name: str, env_id: str) -> dict[str, Any]:
        return {"name": name, "namespace": self._namespace, "labels": env_labels(env_id)}

    def _secret_ref(self, env_var: str, secret_name: str, key: str) -> dict[str, Any]:
        return {"name": env_var, "valueFrom": {"secretKeyRef": {"name": secret_name, "key": key}}}

    def _catalog_ref(self, env_var: str, key: str) -> dict[str, Any]:
        return {
            "name": env_var,
            "valueFrom": {"secretKeyRef": {"name": self._catalog_secret_name, "key": key}},
        }


def _render_annotations(templates: dict[str, str], **values: str | None) -> dict[str, str]:
    """Substitute an exposure annotation map's placeholders (``{host}``, and ``{port}`` on a front
    Service). ``load_config`` trial-renders every template against this same placeholder set, so
    each ``format`` here has its substitutions in hand; ``host`` is ``None`` only without a
    ``dnsSuffix``, where the load refuses a template that names it."""
    return {key: template.format(**values) for key, template in templates.items()}


def _service_port_entries(
    base_name: str, port: int, port_type: PortType, *, target: int | None = None
) -> list[dict[str, Any]]:
    """Map one logical port to its k8s Service ``spec.ports`` entries, each leading to ``target`` in
    the pod, or to ``port`` itself where that is not given. The PortType → L4 expansion is the
    contracts export :func:`port_type_l4_protocols` (D134, export-not-copy): a single-protocol port
    keeps its plain ``base_name``; a ``tcp/udp`` port yields two entries on the same port number
    named ``<base>-tcp`` / ``<base>-udp`` (k8s requires unique names when >1), in the export's
    order. Every entry carries an explicit ``protocol``."""
    protocols = port_type_l4_protocols(port_type)
    target = target or port
    if len(protocols) == 1:
        return [{"name": base_name, "port": port, "targetPort": target, "protocol": protocols[0]}]
    return [
        {
            "name": f"{base_name}-{protocol.lower()}",
            "port": port,
            "targetPort": target,
            "protocol": protocol,
        }
        for protocol in protocols
    ]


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


def deployment_facility_images(config: ControllerConfig) -> frozenset[str]:
    """Every environment-facility image reference ``config`` names, whatever manifest selects it:
    the superset of :meth:`PodComposer.facility_images` — the references the digest cache keeps
    (D274)."""
    refs = [profile.main_container.get("image") for profile in config.profiles.values()]
    refs += [service.container.get("image") for service in config.services.values()]
    refs += [toolchain.container.get("image") for toolchain in config.toolchains.values()]
    refs.append(config.images.local_home)
    if config.kaniko is not None:
        refs.append(config.kaniko.image)
    return frozenset(ref for ref in refs if ref)


def _pin_image(
    spec: dict[str, Any], ref_key: str, policy_key: str, images: Mapping[str, PinnedImage]
) -> str | None:
    """Compose ``spec`` — a container, or an ImageVolume's ``image`` source — at what ``images``
    maps its reference to, the pinned pull policy going only where ``spec`` declares none. Returns
    the reference as written when the composed one differs, else None."""
    written = spec.get(ref_key)
    pinned = images.get(written) if isinstance(written, str) else None
    if pinned is None:
        return None
    spec[ref_key] = pinned.reference
    if pinned.pull_policy is not None:
        spec.setdefault(policy_key, pinned.pull_policy)
    return written if pinned.reference != written else None


def _overlay_resources(base: Any, override: dict[str, Any]) -> dict[str, Any]:
    """``override`` laid over ``base``: ``limits`` and ``requests`` merge key by key, any other key
    is replaced. Builds new dicts — ``base`` is the catalog's, shared by every env (see
    :func:`_zero_memory_request`)."""
    merged = dict(base) if isinstance(base, dict) else {}
    for key, value in override.items():
        current = merged.get(key)
        if key in ("limits", "requests") and isinstance(current, dict) and isinstance(value, dict):
            merged[key] = {**current, **value}
        else:
            merged[key] = value
    return merged


def _service_memory_limit(service: ServiceConfig, override: dict[str, Any] | None) -> str:
    """The memory limit :meth:`PodComposer._service_sidecar` composes a service's container with:
    the catalog container's, with a selector's ``resources`` override laid over it as there."""
    resources = service.container.get("resources")
    if override is not None:
        resources = _overlay_resources(resources, override)
    limit = container_memory_limit({"resources": resources})
    assert limit is not None  # the catalog's by assert_memory_limits, an override keeps the key
    return limit


def _selected_toolchains(
    manifest: Manifest, config: ControllerConfig
) -> list[tuple[str, ToolchainConfig]]:
    """Resolve the manifest's toolchain selectors against the catalog (slice 054), in selector
    declaration order. Indexed, not ``.get``: :func:`validate_catalog_names` refuses a selector
    naming no catalog toolchain ahead of every caller of this — the two pre-provision ones
    (``persistent_overlay_dirs``, ``validate_home_overlays``) and the composition ones alike — so
    the lookup here cannot miss."""
    return [
        (entry.use, config.toolchains[entry.use])
        for entry in manifest.tools
        if isinstance(entry, ToolchainSelector)
    ]


@dataclass(frozen=True)
class _ToolParityEntry:
    """One ``tools`` entry resolved to the attributes the parity/activation/shm folds share (D117),
    keyed by the effective container name ``cexec`` targets (inline by ``.name``, toolchain by
    selector ``.use``): the activation wrapper argv (``None`` = no wrapper), the ``/dev/shm``
    ``sizeLimit`` (``None`` = none), and the ``skip_parity_checks`` run property delivered on the
    tool-activation channel."""

    name: str
    activation_wrapper: list[str] | None
    shm_size: str | None
    skip_parity_checks: bool


def _tool_parity_entries(manifest: Manifest, config: ControllerConfig) -> list[_ToolParityEntry]:
    """Resolve every ``tools`` entry once against the catalog to a :class:`_ToolParityEntry`
    (D117). An inline ``ManifestTool`` contributes its ``.name``/``.activation_wrapper``/
    ``.shm_size`` with the DEFAULT run property (``skip=False`` — an inline tool has no catalog run
    properties, RE-01); a ``ToolchainSelector`` contributes its ``.use`` + the resolved
    ``ToolchainConfig``'s attributes. The single fold
    ``_tool_activation_map`` and ``_shm_volumes`` consume — keyed by the same effective name
    ``cexec`` targets — in ``tools`` declaration order.

    Both the loop and the resolved map walk ``manifest.tools``, so ``selected[use]`` cannot
    KeyError."""
    selected = dict(_selected_toolchains(manifest, config))
    entries: list[_ToolParityEntry] = []
    for entry in manifest.tools:
        if isinstance(entry, ToolchainSelector):
            toolchain = selected[entry.use]
            entries.append(
                _ToolParityEntry(
                    name=entry.use,
                    activation_wrapper=toolchain.activation_wrapper,
                    shm_size=toolchain.shm_size,
                    skip_parity_checks=toolchain.skip_parity_checks,
                )
            )
        else:
            entries.append(
                _ToolParityEntry(
                    name=entry.name,
                    activation_wrapper=entry.activation_wrapper,
                    shm_size=entry.shm_size,
                    # Inline tools carry no catalog run properties, so they fold to the default.
                    skip_parity_checks=False,
                )
            )
    return entries


def _overlay_volume(dirname: str) -> str:
    """A k8s-safe volume name for a home overlay dir (``.cache`` → ``home-cache``)."""
    return f"home-{dirname.lstrip('.')}"


def _svc_volume(name: str) -> str:
    """The hostPath volume name for a service's persistent data subfolder (``svc-postgres``)."""
    return f"svc-{name}"


def _shared_repo_volume(repo_slug: str) -> str:
    """The hostPath volume name for a shared clone (``sharedrepo-<repo-slug>``, D122). Deliberately
    NOT a ``shared-`` prefix — that would false-match ``SHARED_TMP_VOLUME`` (``shared-tmp``). The
    slug is a validated DNS-1123 label ≤50 chars, so ``sharedrepo-<slug>`` is a valid ≤63 volume
    name."""
    return f"{SHARED_REPO_VOLUME_PREFIX}{repo_slug}"


def _shm_volume(name: str) -> str:
    """The per-declaring-sidecar Memory-emptyDir volume name for a tool/toolchain ``/dev/shm``
    (``shm-<container>``, D117); disjoint from ``home-``/``svc-`` and the fixed base names since it
    derives from an already-unique container name."""
    return f"shm-{name}"


def _exec_socket_volume(name: str) -> str:
    """The dedicated socket emptyDir volume name for a container that mounts none of the shared
    runtime scratch (``execsock-<name>``, slice 125); disjoint from every other pod volume prefix by
    the same name-uniqueness argument. Parity sidecars have no volume of their own — their socket
    lives in the shared runtime emptyDir."""
    return f"execsock-{name}"


def _exec_socket_paths(name: str, home_uid: int, image_builder: bool) -> tuple[str, str]:
    """The ONE derivation of a container's exec socket, as ``(bind path, client path)`` — what the
    daemon is told to bind by the container command the composer authors, and what the client reads
    (off the tool-activation channel for a tool sidecar). Deriving both here is what keeps the two
    sides from drifting; they are the same string for a parity sidecar and differ for a container
    holding a dedicated socket volume, mounted at ``/kubecoderenvtools/var`` there and at an
    ordinary ``/run`` literal in the dev container."""
    if image_builder:
        return (
            f"{IMAGE_BUILDER_SOCKET_DIR}/{IMAGE_BUILDER_SOCKET_FILE}",
            f"{_image_builder_socket_dev_dir(name)}/{IMAGE_BUILDER_SOCKET_FILE}",
        )
    path = f"/run/user/{home_uid}/{EXEC_SOCKET_PREFIX}{name}.sock"
    return path, path


def _image_builder_socket_dev_dir(name: str) -> str:
    """Where the DEV container mounts a dedicated socket volume (``/run/kubecoder-exec/<name>``) —
    per-container, so two such containers cannot collide."""
    return f"{IMAGE_BUILDER_SOCKET_DEV_ROOT}/{name}"


def _exec_daemon_command(binary: str, socket: str) -> list[str]:
    """The container command a socket-serving daemon runs: the binary, bound to its own socket. It
    replaces the keep-alive outright — serving the socket is what holds the container open. Both
    daemons take the socket path as ``argv[1]``: every tool sidecar's ``cexecd``, and the image
    builder's ``kanikod``, which appends the chart's executor flags after it."""
    return [binary, socket]


def _host_path(name: str, path: str) -> dict[str, Any]:
    return {"name": name, "hostPath": {"path": path, "type": "DirectoryOrCreate"}}
