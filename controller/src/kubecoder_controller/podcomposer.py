"""PodComposer — compose the per-env Kubernetes objects (R7).

Maps (env-id, repo, manifest, profile, control token) + controller config to the four
objects the controller applies for an environment:

- the **env ConfigMap** (the worker's mounted ``env.json`` = :class:`WorkerEnvConfig`),
- the **per-env control-token Secret** (only the control token; catalog secrets are
  projected by reference, never copied — D031),
- the **env-tier LoadBalancer Service** (app ports + opted-in service ports; holds the
  ``.home`` DNS + LB IP),
- the **env Pod**.

**This module reads the cluster in exactly one place**: :meth:`PodComposer.catalog_names` resolves
the admissible secret names from the LIVE catalog Secret (:class:`SecretCatalog`, one
``get_secret`` per resolution), and raises :class:`CatalogUnavailable` when that Secret cannot be
read or omits one of :data:`REQUIRED_CATALOG_KEYS`. The bring-up and sync seams call it once per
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
  the same checkout in a ``cexec`` session and over the Samba share; the mount set is stamped
  on the pod as the ``SHARED_REPOS_ANNOTATION`` the restart fingerprint reads.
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
- **Per-pod** — ``.local`` is a Kubernetes **ImageVolume** mounting the local-home image's root
  directly at ``$HOME/.local`` (no ``subPath``) — the kubelet distributes ``.local`` (where
  ``.local/bin/claude`` lives) instead of the home-seed init. ``.kube`` is a plain ``emptyDir``
  (``HOME_OVERLAY_DIRS``) that the per-file kubeconfig ``subPath`` mounts land inside, so the
  dir's file set equals the granted set on every start. Neither is ever image-seeded (D116).
- **Per-env persistent** (``hostPath`` under ``<env-id>/home/<dir>``) — a controller system list
  (``.cache``/``.vscode-cli-servers``/``.vscode-server``/``.vscode-remote-containers``/
  ``.vscode-cli-data``) unioned-and-deduplicated with the manifest's
  ``home_overlays`` AND every selected toolchain's ``home_overlays``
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
import re
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from kubecoder_contracts import (
    EnvIssue,
    GithubLevel,
    InstructionSection,
    IssueSeverity,
    Manifest,
    ManifestCapabilities,
    ManifestTool,
    PortType,
    ServiceSelector,
    ToolchainSelector,
    WorkerClaudeCode,
    WorkerCodeTunnel,
    WorkerEnvConfig,
    WorkerGithub,
    WorkerPreamble,
    port_type_l4_protocols,
)

from . import layout, naming
from .config import (
    ControllerConfig,
    ImageBuilderConfig,
    ProfileConfig,
    ServiceConfig,
    ToolchainConfig,
)
from .constants import DEPLOYMENT_ID_ANNOTATION, env_labels, front_service_labels
from .gitclient import repo_slug
from .k8s import K8sClient
from .manifest_reader import ManifestInvalid, is_primary_checkout_dir, repo_dir_name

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

# A per-pod writable emptyDir mounted at /run/kubecoder on the dev container so the worker can
# create /run/kubecoder/env-name there (slice 052): /run is root-owned 0755 and the dev container
# runs as a non-root uid, so it cannot write to /run directly, and provisioning the directory in
# the dev image is out of scope. It is NOT a home overlay (the path is outside $HOME), so it is a
# standalone emptyDir + fixed-literal mount mirroring the ``state`` volume, not routed through
# _overlay_volume / HOME_OVERLAY_DIRS.
RUN_KUBECODER_VOLUME_NAME = "run-kubecoder"
RUN_KUBECODER_MOUNT_PATH = "/run/kubecoder"

# A per-pod ephemeral emptyDir mounted at /etc/claude-code on the dev container, where the worker
# renders the per-env Claude preamble (CLAUDE.md) as Claude Code's system-level memory (D137).
# Per-pod + unshared: the preamble is per-env and re-rendered every start, so it must never leak
# between envs or persist across pods. /etc/claude-code is outside $HOME (and /etc is root-owned,
# but the pod-level fsGroup = env uid makes the emptyDir group-writable), so it is a standalone
# emptyDir + fixed-literal mount mirroring /run/kubecoder — NOT routed through _overlay_volume /
# HOME_OVERLAY_DIRS. Dev-container-only: Claude runs only there, so no tool/service sidecar gets it.
ETC_CLAUDE_CODE_VOLUME_NAME = "etc-claude-code"
ETC_CLAUDE_CODE_MOUNT_PATH = "/etc/claude-code"

# Shared per-pod runtime scratch mounted into the dev container AND every tool sidecar (D117), so a
# unix socket / runtime path (VS Code IPC, a /tmp build artefact, an X/wayland socket) made in one
# is reachable from the other — a tool sidecar shares the dev container's /tmp + /run/user/<uid>
# namespace, differing only by which binaries the image ships. Plain emptyDirs (A5): every container
# runs as uid ``storage.home_uid`` under ``fsGroup``, so no mode/chmod is needed, and no TMPDIR/
# XDG_RUNTIME_DIR env var is set (mounts only). Service sidecars + init containers get neither. The
# fixed names are disjoint from every other pod volume (worker/env-config/work/state/run-kubecoder/
# etc-claude-code/home/home-*/svc-*/kubeconfig/shm-*).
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

# A build container's two ``/kubecoderenvtools`` mounts, the operator-chosen nonstandard prefix
# that keeps such a container's paths from colliding with anything a build might want to write.
# Both are SIBLINGS under it: a mount nests inside an ImageVolume only where the mountpoint already
# exists in the image root, and this cluster silently ignores ``subPath`` on an ImageVolume (root
# ``docs/platform/cluster-quirks.md``). The ship image's root IS its ``bin`` directory, so mounting
# that root whole at BUILD_TOOL_WORKER_MOUNT_PATH puts the worker's binaries directly under it —
# the same shape the dev container gets one level up.
BUILD_TOOL_ENV_ROOT = "/kubecoderenvtools"
BUILD_TOOL_WORKER_MOUNT_PATH = f"{BUILD_TOOL_ENV_ROOT}/bin"
BUILD_TOOL_SOCKET_DIR = f"{BUILD_TOOL_ENV_ROOT}/var"
# The socket file inside a build container's own dedicated emptyDir. The dev container mounts that
# same volume — it must, or the client cannot reach the socket — but at an ordinary fixed literal
# of its own (the ``/run/kubecoder`` shape), which is what keeps the ``/kubecoderenvtools`` prefix
# gated to the build container. Per-container: the volume reaches that sidecar and the dev
# container and nothing else, so a build container sees its own socket and no other container's.
BUILD_TOOL_SOCKET_FILE = "exec.sock"
BUILD_TOOL_SOCKET_DEV_ROOT = "/run/kubecoder-exec"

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

# The interim ``imagePullPolicy`` every container whose image comes from ``controllerConfig``
# declares (D145, amended by slice 100): the catalog images float on mutable tags and the version
# pinning D145 describes has not landed, so a node already holding the layer would otherwise keep
# serving a stale rebuild. The two composers that build their container dict FROM SCRATCH —
# ``_home_seed_init`` and ``_samba_sidecar`` — set it from here; every container copied from a raw
# catalog ``container``/``mainContainer`` dict carries the chart's own
# declaration through untouched instead. It is stated explicitly even where the kubelet's default
# for a ``:latest`` reference already yields ``Always``, so that these sites plus the chart's
# ``controllerConfig`` block are the WHOLE removal checklist when version pinning lands and no part
# of the sunset is invisible. Two deliberate carve-outs: author-supplied inline ``ManifestTool``
# images (used as the repo author specifies) and the three ImageVolumes (see ``_volumes``).
CONFIG_IMAGE_PULL_POLICY = "Always"

# ``~/.kube`` is a per-pod ephemeral emptyDir. The three kubeconfig subPath mounts land INSIDE it
# (``_home_stack_mounts`` emits this overlay ahead of them), so the dir the pod sees is created
# fresh every start and its file set always equals the granted set. Without it the mounts land
# straight on the fleet-shared home, where the kubelet leaves a zero-byte mountpoint stub behind
# for each file — root-owned, so no in-pod process can remove it — and an env that never held
# ``kubePrdWrite`` still shows a ``config-prd-write``. Being per-pod also makes the dir writable
# by the env uid, so kubectl's discovery cache works.
KUBE_OVERLAY_DIRNAME = ".kube"
# Per-pod emptyDir home overlays: ephemeral, never image-seeded, never reaching the shared home
# (D116). Everything else is either the per-env persistent tier (SYSTEM_PERSISTENT_OVERLAY_DIRS)
# or the ``.local`` Kubernetes ImageVolume (see LOCAL_OVERLAY_DIRNAME / _volumes).
HOME_OVERLAY_DIRS: tuple[str, ...] = (KUBE_OVERLAY_DIRNAME,)
# The controller's built-in per-env persistent overlay dirs (D096): each is hostPath-backed
# under ``<env-id>/home/<dir>`` (not an emptyDir, not the shared home), starts empty, and
# survives a pod restart. Unioned-and-deduplicated with the manifest's ``home_overlays`` AND
# every selected toolchain's ``home_overlays`` by ``persistent_overlay_dirs``. ``.cache`` lives
# here (generic enough that every env benefits); tool-specific caches (e.g. npm's ``.npm``) are
# NOT built in — the toolchain that owns the tool declares them (slice 116). The VS Code server
# trees keep a tunnel/remote session's installed servers per env; ``.vscode-cli-data`` holds the
# tunnel's ``code_tunnel.json`` identity (per env, so it survives the pod — D088). New entries are
# appended last so the existing entries' order stays stable.
SYSTEM_PERSISTENT_OVERLAY_DIRS = (
    ".cache",
    ".vscode-cli-servers",
    ".vscode-server",
    ".vscode-remote-containers",
    ".vscode-cli-data",
)
# The per-env folder level under which each catalog service's persistent data subfolder lives
# (``<env-id>/sidecars/<subfolder>``); applied identically by the composer hostPath and storage.
SIDECARS_SUBDIR = "sidecars"
# The shared ZFS home volume, mounted at ``storage.home_path`` on the dev container and every
# tool sidecar. The restart fingerprint locates the pod's home root through THIS name (the only
# mount whose path is the home root itself), so the overlay stack mounted over it can be read off a
# running pod without re-spelling the configured home path — hence one constant, not a literal.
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

# The init-container name the composer emits, factored so the reserved-name collision check
# (a tool name must not shadow it) and the emitting code share one source.
HOME_SEED_NAME = "home-seed"

# Controller-internal pod annotation (NOT a wire contract): the comma-joined names of the
# manifest tool sidecars composed into this pod (slice 023, D6). The restart fingerprint reads
# it from both the running pod and the composed candidate to tell tool sidecars apart from
# catalog-service sidecars (both are non-fixed init containers). Omitted when there are no tools.
TOOL_SIDECARS_ANNOTATION = "kubecoder.local/tool-sidecars"

# Controller-internal pod annotation (NOT a wire contract): the shared-repo mounts composed into
# this pod (D122, slice 058), sorted comma-joined ``"<mount path>=<repo-slug>"`` pairs. The restart
# fingerprint reads it from both the running pod and the composed candidate so an add/remove/toggle
# of a shared repo (which changes the pod's mount set) yields a ``shared_repos`` restart delta.
# Omitted when there are no shared repos. Classification is by this annotation — NOT by a volume
# name prefix — because a ``shared-`` prefix would false-match SHARED_TMP_VOLUME.
SHARED_REPOS_ANNOTATION = "kubecoder.local/shared-repos"

# Kubeconfig file-projection (D085): each catalog key is projected as its own Secret volume
# (selecting exactly that key) + a subPath dev-container volumeMount that lands it as a FILE
# at the target path under ``~/.kube`` — by reference from the ESO catalog (D031), never
# copied. The base ``config`` is projected for EVERY env; the two write files are gated on the
# effective grant. Fixed key→path constants — controller-authored, not manifest-declared, which is
# why all three are required of the catalog unconditionally (:data:`REQUIRED_CATALOG_KEYS`).
KUBECONFIG_BASE_KEY = "kubeconfig"
KUBECONFIG_DEV_WRITE_KEY = "kubeconfig-dev-write"
KUBECONFIG_PRD_WRITE_KEY = "kubeconfig-prd-write"
KUBECONFIG_BASE_FILE = "config"
KUBECONFIG_DEV_WRITE_FILE = "config-dev-write"
KUBECONFIG_PRD_WRITE_FILE = "config-prd-write"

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
BUILD_TOOL_BUILD_DAEMON_BINARY = f"{BUILD_TOOL_WORKER_MOUNT_PATH}/kanikod"
# Where the client finds the socket, projected onto the dev container. Its ABSENCE is the signal
# the client reads for "this environment has no image builder" (worker ``internal/kaniko``), so it
# is composed on exactly the envs that get a builder and never stat-inferred in the pod.
IMAGE_BUILDER_SOCKET_ENV_VAR = "KUBECODER_IMAGE_BUILDER_SOCKET"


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
    # What composition had to drop or substitute to build the objects above — one ``warning`` per
    # unknown catalog-backed manifest name (:func:`degrade_catalog_names`), empty for a clean
    # manifest. THE ONLY ROUTE these decisions travel: ``_bring_up`` appends them to the env's
    # stored startup-issues list, and the sync path — which composes a CANDIDATE and creates no pod
    # from it — simply never reads the field. A degrade that recorded itself from inside the
    # composer would file against a startup that never happened, on a list slice 103 clears at
    # bring-up and not at sync.
    issues: list[EnvIssue]


def short_tunnel_name(env_id: str) -> str:
    """A VS Code tunnel name ≤20 chars (de-risk #3): ``kubecoder-<6hex suffix of env-id>``."""
    return f"kubecoder-{env_id.rsplit('-', 1)[-1]}"[:20]


# A DNS-1123 *label*: lowercase alphanumerics and ``-``, starting and ending alphanumeric. The
# derived overlay volume name (``home-<dir>``) must satisfy this (it becomes a k8s object name).
_DNS1123_LABEL = re.compile(r"^[a-z0-9]([-a-z0-9]*[a-z0-9])?$")


def persistent_overlay_dirs(manifest: Manifest, config: ControllerConfig) -> list[str]:
    """The env's per-env persistent overlay dirs (D096/D115): the controller system list, then each
    ``manifest.home_overlays`` entry, then every selected toolchain's ``home_overlays`` (in
    selector-declaration order) — each appended only if not already present, deduplicated by EXACT
    dirname across all three sources, preserving order (system → manifest → toolchain). This single
    helper is the source of truth for BOTH the pod volumes/mounts (``_volumes`` / ``_dev_mounts``)
    AND the host ``home/<dir>`` mkdir+chown (``storage.ensure_env``), so the dirs the pod mounts
    always equal the dirs storage provisions. A selector naming no catalog toolchain contributes
    nothing here (``_catalog_tools``), and this runs on the create path ahead of ``ensure_env``, so
    a dropped toolchain's overlay dir is never provisioned either."""
    dirs = list(SYSTEM_PERSISTENT_OVERLAY_DIRS)
    seen = set(dirs)
    for overlay in manifest.home_overlays:
        if overlay not in seen:
            dirs.append(overlay)
            seen.add(overlay)
    for _name, toolchain in _selected_toolchains(manifest, config):
        for overlay in toolchain.home_overlays:
            if overlay not in seen:
                dirs.append(overlay)
                seen.add(overlay)
    return dirs


# Every controller built-in home-overlay dir whose derived volume name a manifest/toolchain entry
# may not collide with: the local-home ImageVolume, the per-pod ephemeral emptyDirs
# (``HOME_OVERLAY_DIRS`` — ``.kube``), AND the system persistent list (which now includes
# ``.vscode-cli-data``). A duplicate volume name is an invalid pod — EXCEPT a verbatim system-list
# entry, which is a legitimate dedup (handled in validate_home_overlays).
_RESERVED_OVERLAY_DIRS = (
    LOCAL_OVERLAY_DIRNAME,
    *HOME_OVERLAY_DIRS,
    *SYSTEM_PERSISTENT_OVERLAY_DIRS,
)


def validate_home_overlays(manifest: Manifest, config: ControllerConfig) -> None:
    """Reject a home-overlay set the controller can't realize, over the FULL effective set (D096/
    D115): ``manifest.home_overlays`` followed by every selected toolchain's ``home_overlays``.

    A pure, free-standing validator (not a composer method) so it can run both inside ``_pod``
    (the sync path composes a candidate but never provisions) AND from ``_bring_up`` *before*
    ``storage.ensure_env`` mkdir's anything (the create path, so a rejected create leaves no
    stray ``home/<bad>`` dir on disk). Calling it twice on the create path is harmless. Raises
    :class:`ManifestInvalid`, surfacing as sync ``422`` / a create that enters recovery mode
    (D205) like the other admission guards. A selector naming no catalog toolchain is
    dropped before it gets here (``_catalog_tools``), so a toolchain the pod never receives cannot
    refuse the environment on the strength of an overlay it never contributes. The contract layer
    already rejected blank/``/``/``.``/``..``/absolute manifest entries; a toolchain overlay is
    operator-authored config but the same derived-name + DNS-1123 checks apply so a typo surfaces
    cleanly rather than as an invalid pod.

    The collision checks are all on the **derived** volume name ``_overlay_volume(entry)`` (=
    ``home-<entry.lstrip('.')>``), because that — not the authored string — is what becomes a
    k8s volume name and what a duplicate makes an invalid pod. The ONE unified rule (D115):

    1. **Dedup by EXACT dirname first** — an entry whose exact dirname was already accepted (a
       system-list member, or an earlier manifest/toolchain entry, even a repeat within one source)
       is a dedup → ``continue``, never a collision. This matches :func:`persistent_overlay_dirs`,
       which already silently dedups identical dirnames.
    2. **Built-in-tier collision** — a NON-verbatim dir whose derived ``vol`` is a reserved built-in
       name (the ImageVolume ``.local`` or a per-pod ephemeral). So ``.cache`` (a verbatim
       system-list member) is an allowed dedup, but ``cache``/``local``/``.kube`` are rejected —
       the per-pod ``.kube`` emptyDir is not in the system list, so even its verbatim spelling is a
       collision rather than a dedup, and a second mount at ``$HOME/.kube`` would be an invalid pod.
    3. **Different-dotting collision** — two DIFFERENT dirnames deriving the same ``vol`` (e.g.
       manifest ``gradle`` + toolchain ``.gradle`` → both ``home-gradle``) cannot coexist; named
       with both sources.
    4. **DNS-1123/length** — ``vol`` is not a valid DNS-1123 label (≤63 chars on the derived name).

    Ordinary names (``.gradle``/``.m2``/``.cargo``/``.nuget``) pass.
    """
    candidates: list[tuple[str, str]] = [
        (overlay, "manifest") for overlay in manifest.home_overlays
    ]
    for name, toolchain in _selected_toolchains(manifest, config):
        candidates += [(overlay, f"toolchain {name!r}") for overlay in toolchain.home_overlays]

    system_verbatim = frozenset(SYSTEM_PERSISTENT_OVERLAY_DIRS)
    reserved_volumes = frozenset(_overlay_volume(d) for d in _RESERVED_OVERLAY_DIRS)
    seen_dirname: set[str] = set()  # exact dirnames already accepted (rule 1 dedup)
    seen_vol: dict[str, str] = {}  # derived vol -> the source/entry that first produced it
    for overlay, source in candidates:
        vol = _overlay_volume(overlay)
        if not (len(vol) <= 63 and _DNS1123_LABEL.match(vol)):
            raise ManifestInvalid(
                f"{source} home overlay {overlay!r} derives an invalid Kubernetes volume name "
                f"{vol!r} (must be a DNS-1123 label: lowercase alphanumerics and '-', ≤63 chars)"
            )
        if overlay in seen_dirname or overlay in system_verbatim:
            continue  # EXACT-dirname dedup (rule 1) — incl. a verbatim built-in persistent dir
        if vol in reserved_volumes:
            raise ManifestInvalid(
                f"{source} home overlay {overlay!r} derives the volume name {vol!r}, which "
                "collides with a built-in home tier (a per-pod ephemeral or the local-home "
                "ImageVolume) — not per-env persistent"
            )
        if vol in seen_vol:
            raise ManifestInvalid(
                f"{source} home overlay {overlay!r} derives the volume name {vol!r}, already "
                f"derived by {seen_vol[vol]} — two entries cannot map to one volume"
            )
        seen_dirname.add(overlay)
        seen_vol[vol] = f"{source} home overlay {overlay!r}"


def validate_shared_repos(manifest: Manifest, config: ControllerConfig) -> None:
    """Reject a shared-repo set the controller can't realize (CT-03), a free-standing admission
    guard mirroring :func:`validate_home_overlays`: run inside ``_pod`` (the sync path composes a
    candidate but never provisions) AND from ``_bring_up`` *before* ``storage.ensure_env`` clones
    anything (the create path). Raises :class:`ManifestInvalid`, surfacing as sync ``422`` / a
    create that enters recovery mode (D205) like the other admission guards.
    ``config`` is accepted for signature parity with the other guards (both are called at the same
    two seams); the checks need only the urls.

    For each ``shared`` extra: parse its url to ``owner/Name`` (github-HTTPS-only, Q3) and derive
    the repo-slug via the SINGLE :func:`gitclient.repo_slug` source; reject an unparseable url or a
    derived slug that is not a valid DNS-1123 label (e.g. an empty slug). Then reject two shared
    repos deriving the same repo-slug (a dedup collision on different urls → one clone folder for
    two repos). A duplicate mount ``path`` is the contract's job now: ``Manifest`` rejects a
    repeated ``repos[].path`` across all repos at parse (D134), strictly broader than a shared-only
    check."""
    seen_slug: dict[str, str] = {}  # repo-slug -> the url that first derived it
    for extra in manifest.repos:
        if not extra.shared:
            continue
        try:
            slug = repo_slug(extra.url)
        except ValueError as exc:
            raise ManifestInvalid(str(exc)) from exc
        if not (len(slug) <= 63 and _DNS1123_LABEL.match(slug)):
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
    anything is cloned or provisioned, and the compose seam the sync path drives — but from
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


# The catalog keys the CONTROLLER ITSELF composes with, as opposed to the names an operator's
# manifest declares. This is the minimal set the deployment requires from ESO (D031), and
# ALL of it is required regardless of how important any single key is: the demarcation is who
# DECLARES the key, not per-key severity, so there is no per-key special-casing and no gating on
# whether a given environment happens to project one. Derived from the composition constants rather
# than re-listed, so a controller-authored key cannot drift out of the check.
REQUIRED_CATALOG_KEYS: frozenset[str] = frozenset(
    {
        *GITHUB_CATALOG_KEY.values(),
        KUBECONFIG_BASE_KEY,
        KUBECONFIG_DEV_WRITE_KEY,
        KUBECONFIG_PRD_WRITE_KEY,
    }
)

# ONE title for both unusable-catalog conditions on the SYNC seam's 503, settled here so the two
# cannot drift into separate wordings. It names the CATALOG: neither condition is a fault in the
# operator's ``.kubecoder/config.yaml``, and a title saying so would send them to fix a file that is
# fine. The bring-up seam has no use for it — it takes the same refusal into recovery mode (D205),
# where the message rides that mode's own error entry.
CATALOG_UNAVAILABLE_TITLE = "the secret catalog is unavailable"


class CatalogUnavailable(Exception):
    """The catalog Secret is not usable — it could not be read **at all** (absent, or the API read
    failed), or it read fine but omits one of the controller's own :data:`REQUIRED_CATALOG_KEYS`.

    Deliberately **not** a :class:`ManifestInvalid`. Nothing about the manifest is wrong, so this
    must not reach the ``validation_error`` / ``.kubecoder/config.yaml is invalid`` mapping that
    exception carries on sync, and the two are titled apart wherever they surface. At bring-up they
    share ONE outcome — the environment enters recovery mode (D205) rather than dying, because a
    catalog nobody can read leaves nothing to compose with and the floor needs none of it. It is an
    upstream dependency failure, which is why the sync seam answers ``503`` rather than ``422``.

    Kept strictly separate from "the catalog read fine but a manifest names a key it lacks", which
    stays a ``ManifestInvalid``. Collapsing an unreadable catalog into an empty admissible set would
    turn one ESO hiccup into a fleet-wide admission outage hitting every running env's next sync —
    the whole reason the two branches exist."""


class SecretCatalog:
    """The single live source of the admissible secret names: the **key set** of the
    ESO-materialised catalog Secret named by ``Settings.catalog_secret_name``.

    Reads the Secret's ``data`` **keys only, never a value**. The controller has no business
    decrypting catalog contents — catalog secrets reach a pod by ``secretKeyRef`` and are never read
    into the controller (D031); see ``docs/kubernetes/secrets-and-kubeconfig.md``.

    One cluster read per resolution, no cache. Resolution happens per bring-up attempt and per sync,
    not per projection pass, so the read is cheap where it lands; a cache would instead make the
    delay between an ESO update and the controller admitting the new key unpredictable, and that
    staleness window would become part of the admission contract."""

    def __init__(self, k8s: K8sClient, secret_name: str) -> None:
        self._k8s = k8s
        self._secret_name = secret_name

    @property
    def secret_name(self) -> str:
        """The Secret's name — also what the composer emits as ``secretKeyRef.name``, so the name
        the controller READS the catalog from and the name it REFERENCES cannot drift apart."""
        return self._secret_name

    def names(self) -> frozenset[str]:
        """The admissible catalog key names, with the controller's own required keys asserted.

        Raises :class:`CatalogUnavailable` for both fatal conditions, which the caller must not
        collapse into an empty set:

        - the Secret could not be read at all — absent (``get_secret`` returns ``None`` on 404) or
          any other ``ApiException`` (403, 500, timeout), which ``K8sClient._get`` re-raises;
        - the Secret read fine but omits a :data:`REQUIRED_CATALOG_KEYS` entry. A Secret with an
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
        missing = REQUIRED_CATALOG_KEYS - names
        if missing:
            raise CatalogUnavailable(
                f"the catalog Secret {self._secret_name!r} is missing "
                f"{', '.join(sorted(missing))}, which the controller declares for itself and "
                "requires of the deployment as a whole — not per environment. "
                "Has ESO synced the catalog?"
            )
        return names


@dataclass(frozen=True)
class DegradedManifest:
    """What :func:`degrade_catalog_names` decided: the manifest composition will actually build
    from, and one ``warning`` per name it had to drop or substitute to get there.

    ``manifest`` is the input with three of the four unknown catalog-backed names **resolved away**
    — an unknown ``profile`` blanked (so the resolver falls back to the default), an unknown
    ``services`` entry removed, an unknown ``secrets`` entry removed. Composition reads this one and
    never the original, which is what makes those three drops reach every dereference site at once
    (see :meth:`PodComposer.compose`). An unknown ``tools[].use`` is recorded here but dropped by
    :func:`_catalog_tools`, which reaches the create path's pre-``compose`` provisioning too.

    ``issues`` is empty for a clean manifest — the overwhelmingly common case, where the returned
    ``manifest`` is the input object itself."""

    manifest: Manifest
    issues: list[EnvIssue]


def _degrade_warning(title: str, detail: str) -> EnvIssue:
    """One degrade entry for the env's startup-issues list (slice 103's channel).

    Always ``warning``, never ``error``: ``error`` means the environment could not start, and none
    of these stops it starting (D165). The ``time`` is set — this is a decision recorded when it was
    made, not a condition re-derived on every read, so it follows the stored-entry convention rather
    than the live producers' null."""
    return EnvIssue(
        severity=IssueSeverity.warning,
        title=title,
        detail=detail,
        time=datetime.now(UTC),
    )


def unresolvable_service_secrets(
    service: ServiceConfig, catalog_names: frozenset[str]
) -> list[str]:
    """The catalog keys ``service.secrets`` declares that the live catalog does not hold, sorted.

    Non-empty ⇒ the service is DROPPED (:func:`degrade_catalog_names`): a sidecar that started
    without one of its declared secrets would be healthy-looking and broken on every request.

    The predicate both halves of that drop share — the composer's, and
    ``EnvironmentService._service_subfolders``, which decides the service data directories before
    ``compose`` is ever called. Neither may re-derive it: divergence leaves an orphan
    ``sidecars/<subfolder>`` for a sidecar that was never composed."""
    return sorted({key for key in service.secrets.values() if key not in catalog_names})


def degrade_catalog_names(
    manifest: Manifest,
    config: ControllerConfig,
    catalog_names: frozenset[str],
    *,
    catalog_secret_name: str,
) -> DegradedManifest:
    """Resolve away the catalog-backed manifest names that do not exist, recording what that cost.

    The four names the composer would otherwise dereference blind — ``profile`` (against
    ``config.profiles``), every ``services`` entry (``config.services``), every ``secrets``
    **value** (against ``catalog_names``) and every ``tools`` selector's ``use``
    (``config.toolchains``) — no longer refuse the manifest. An unknown one is **decided around**
    and the decision written down:

    ===================== ================================ ==================================
    manifest name         composition does                 records
    ===================== ================================ ==================================
    unknown ``secrets``   omits that env var               a warning naming the env var + key
    unknown ``profile``   substitutes the configured       a warning naming both
                          default
    unknown ``services``  drops the entry entirely         a warning naming the service
    unknown ``tools[].``  drops the toolchain entirely     a warning naming the selector
    ``use``
    ===================== ================================ ==================================

    A known ``services`` entry takes the same drop for a second reason: the CATALOG entry declares
    a ``secrets`` key the live catalog does not hold (:func:`unresolvable_service_secrets`). The
    manifest is blameless there — the fault is the catalog's — so only the warning's remedy
    differs.

    The environment **starts** in every case. The operator's reason for wanting this is diagnosis
    ergonomics: an unknown name is very hard to correct from *outside* a dead environment, and a
    running one is what makes the problem fixable at all.

    NOT a degrade, and the distinction is the one most easily broken here: an **absent or empty**
    ``profile`` is a legitimate request for the default, not a mistake. ``ControllerConfig.profile``
    resolves ``name or default_profile``, so the check below is FALSY-gated to agree with it. Gating
    on ``is not None`` instead would file a warning against every environment that never named a
    profile.

    ``catalog_names`` is the admissible secret-name set, resolved LIVE from the catalog Secret by
    :meth:`SecretCatalog.names`; ``catalog_secret_name`` is that Secret's name, which the secret
    warning points the operator at. Taking the set as a parameter is what keeps this function
    **pure**: resolving it is a cluster read, and the bring-up/sync seam pays for it once per
    attempt (:meth:`PodComposer.catalog_names`).

    The two conditions that stay FATAL are not here and are not affected: a catalog that cannot be
    read at all, and one missing a controller-enumerated key, both raise :class:`CatalogUnavailable`
    out of :meth:`SecretCatalog.names` while ``catalog_names`` is being resolved. A manifest name
    that is unknown *because* the catalog is unusable therefore never reaches this function — the
    fatal branch wins and composition fails, as it must.

    **Three of the four drops are applied by the returned manifest; the toolchain's is not.** This
    function only RECORDS the dropped ``tools[].use`` — :func:`_catalog_tools` is what removes it
    from composition, because the create path resolves toolchains before ``compose`` is ever called
    and a drop carried by the rebind alone would still provision their overlay dirs. Both halves
    read ``config.toolchains``, so they decide the same selectors."""
    issues: list[EnvIssue] = []
    updates: dict[str, Any] = {}

    # FALSY, not ``is not None`` — see the docstring: ``profile: ""`` means the default and always
    # has. Blanking the name is how the substitution is applied: ``ControllerConfig.profile(None)``
    # resolves ``default_profile``, whose own catalog membership ``config.py`` checks at load, so
    # the fallback cannot itself miss.
    if manifest.profile and manifest.profile not in config.profiles:
        issues.append(
            _degrade_warning(
                f"profile {manifest.profile!r} is not in the catalog, so the environment was "
                f"composed on the default profile {config.default_profile!r} instead",
                "Correct the profile name in .kubecoder/config.yaml, then restart the environment "
                "to compose it on the profile you asked for.",
            )
        )
        updates["profile"] = None

    # ``_normalized_services`` is the ONE place a ``services`` entry is unwrapped, and it yields one
    # pair per entry in order — so zipping it against the raw entries drops the unknown ones while
    # keeping each survivor in its authored form (bare name or ``{use, expose}`` selector).
    kept_services: list[str | ServiceSelector] = []
    for entry, (name, _expose) in zip(
        manifest.services, _normalized_services(manifest), strict=True
    ):
        service = config.services.get(name)
        if service is None:
            issues.append(
                _degrade_warning(
                    f"service {name!r} is not in the catalog, so it was dropped from the "
                    "environment",
                    "The environment is running without it — no sidecar, no data directory and no "
                    "exposed ports. Correct the service name in .kubecoder/config.yaml, then "
                    "restart the environment.",
                )
            )
            continue
        # A catalog service is dropped WHOLE when the catalog lacks a key it declares — the
        # operator's manifest is fine, so the remedy named here is the catalog's, not the
        # manifest's.
        missing = unresolvable_service_secrets(service, catalog_names)
        if missing:
            issues.append(
                _degrade_warning(
                    f"service {name!r} was dropped from the environment: the catalog is missing "
                    + ", ".join(repr(key) for key in missing),
                    "The environment is running without it — no sidecar, no data directory and no "
                    f"exposed ports. Has ESO synced the catalog Secret {catalog_secret_name!r} "
                    "yet? Once the key is there the environment has to be restarted to pick the "
                    "service up.",
                )
            )
            continue
        kept_services.append(entry)
    if len(kept_services) != len(manifest.services):
        updates["services"] = kept_services

    kept_secrets: dict[str, str] = {}
    for env_var, key in manifest.secrets.items():
        if key in catalog_names:
            kept_secrets[env_var] = key
            continue
        issues.append(
            _degrade_warning(
                f"secret {env_var} was not injected: the catalog holds no key {key!r}",
                f"The environment is running without {env_var}. Has ESO synced the catalog "
                f"Secret {catalog_secret_name!r} yet? The variable is injected at startup, so "
                "once the key is there the environment has to be restarted to pick it up.",
            )
        )
    if len(kept_secrets) != len(manifest.secrets):
        updates["secrets"] = kept_secrets

    # The fourth name, whose DROP is not applied here — see the docstring and ``_catalog_tools``.
    # Filed from this one call so the count is a property of the manifest, not of how often
    # composition happens to resolve the selectors (``_selected_toolchains`` runs ten or more times
    # per compose, a figure that rises with the sidecar count). One entry per dropped selector per
    # attempt, whatever the manifest declares. The contract layer already rejects a repeated tool
    # name, so no dedup is needed on top.
    for entry in manifest.tools:
        if isinstance(entry, ToolchainSelector) and entry.use not in config.toolchains:
            issues.append(
                _degrade_warning(
                    f"toolchain {entry.use!r} is not in the catalog, so it was dropped from the "
                    "environment",
                    "The environment is running without its sidecar, exposed ports, home overlays "
                    "and instructions. Correct the tool's 'use' name in .kubecoder/config.yaml, "
                    "then restart the environment.",
                )
            )

    return DegradedManifest(
        manifest.model_copy(update=updates) if updates else manifest, issues
    )


def _zero_memory_request(container: dict[str, Any]) -> None:
    """Book **no** memory request for a composed container that declares a memory limit (D124).

    Kubernetes defaults an omitted request **to the container's limit**, in the API server's
    defaulting pass — *before* admission plugins run, so a namespace ``LimitRange`` carrying
    ``defaultRequest.memory: "0"`` never reaches a container that declares a limit. A limits-only
    container therefore books its full limit as a scheduling request. Capacity here is governed
    solely by the environment *count* cap (``maxEnvironments``), so the composer writes
    ``requests.memory: "0"`` itself: limits still cap per-container usage, but the scheduler-facing
    request is 0 — a deliberate overcommit (``docs/lifecycle/admission.md``).

    **Memory only.** No other resource key ever gains a request: the dev container's
    ``restart_fingerprint._normalized_resources`` member compares every NON-memory key in *both*
    ``limits`` and ``requests``, so injecting (say) a cpu request would churn a false
    ``restart_required`` delta on every running env at the first sync after a deploy.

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
    default resolves), no services, no tools, no ports, no home overlays, no extra or shared repos,
    no secrets — and ``github: none``, because a recovery pod is not the environment the operator
    declared and gets no token it did not compose for (R4). A future "could recovery also mount X"
    is a decision to re-take, not a gap to fill.

    The two kube write grants are declared ``False`` rather than left to inherit the deployment
    default: the floor mounts no kubeconfig at all (:meth:`PodComposer._kubeconfig_projections`
    composes it against an empty catalog-name set), and these are the fields the worker's
    present-flags read, so declaring them is what keeps the worker from listing a file the pod does
    not carry (D085).

    What still rides is the env's own IDENTITY, which is not configuration input: its repo — hence
    ``cwd``, so the dev lands in the checkout they are here to fix — its display name, its tokens
    and its dataset, all of which the composer applies to every pod regardless of manifest content.

    Deliberately NOT :func:`manifest_reader.build_default_manifest`: that is D060's absent-file
    onboarding manifest, it is per-deployment configuration (``defaultManifest.github`` is ``rw`` on
    this deployment), and composing the floor through it would rebuild the inference this design
    deletes."""
    return Manifest(
        cwd=repo_dir_name(repo),
        capabilities=ManifestCapabilities(
            github=GithubLevel.none, kube_dev_write=False, kube_prd_write=False
        ),
    )


class PodComposer:
    def __init__(
        self,
        config: ControllerConfig,
        namespace: str,
        catalog: SecretCatalog,
        deployment_id: str,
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
        self._config = config
        self._namespace = namespace
        self._catalog = catalog
        self._catalog_secret_name = catalog.secret_name
        self._deployment_id = deployment_id

    def catalog_names(self) -> frozenset[str]:
        """Resolve the live admissible catalog key set — a cluster read, not a free call. Raises
        :class:`CatalogUnavailable` if the catalog Secret cannot be read or omits one of the
        controller's own :data:`REQUIRED_CATALOG_KEYS`.

        The ONE resolution a bring-up attempt or a sync makes: both seams call this and hand the
        set to :meth:`compose`, which never reads the catalog itself. That is what couples the
        create path's two consumers of it — ``EnvironmentService._service_subfolders``, which
        provisions the service data directories *before* composition, and
        :func:`degrade_catalog_names`, which drops the services — to one answer. Two reads could
        disagree: ESO rewrites the Secret asynchronously and the slow clone/chown region sits
        between them. The disagreement leaves either an orphan ``sidecars/<subfolder>`` or a
        composed sidecar whose data directory the kubelet then creates root-owned (the hostPath
        mount is ``DirectoryOrCreate``), which no later bring-up repairs.

        The create seam calls it inside its manifest ``try``, still ahead of ``storage.ensure_env``:
        neither condition is fatal — both enter recovery mode (D205) — but the resolution has to
        precede the provisioning it decides."""
        return self._catalog.names()

    def compose(
        self,
        env_id: str,
        repo: str,
        manifest: Manifest,
        control_token: str,
        self_action_token: str,
        name: str | None,
        *,
        catalog_names: frozenset[str],
    ) -> ComposedEnv:
        # ``name`` is the env's optional display name (slice 052), threaded down to the dev
        # container's ``KUBECODER_ENVIRONMENT_NAME`` env var (omitted when None — never on the
        # manifest/WorkerEnvConfig, so it stays off the worker Go-codegen closure — A2a/CN-01).
        #
        # Resolve away an unknown profile / service / secrets value HERE, ahead of the profile
        # lookup on the next line and of the ``config.services[...]`` reads in the ConfigMap +
        # Service builders below (their kwargs evaluate before ``_pod``'s, where the other two
        # guards sit). This is the only placement that reaches the SYNC seam AND the only one that
        # is early enough: a filter applied after those kwargs have already dereferenced the catalog
        # still raises a raw KeyError → an unhandled 500 on sync. REBINDING ``manifest`` is how that
        # is enforced rather than remembered — every builder below is handed the degraded manifest
        # because there is no other one left in scope.
        #
        # The fourth name, an unknown ``tools[].use``, is only RECORDED here — ``_catalog_tools``
        # drops it, one layer below the rebind, because the create path resolves toolchains before
        # this method is reached at all.
        #
        # ``catalog_names`` is the caller's already-resolved key set and is never re-read here: the
        # create seam decides the ``sidecars/<subfolder>`` dirs off the same set before this method
        # is reached (:meth:`catalog_names`).
        degraded = degrade_catalog_names(
            manifest,
            self._config,
            catalog_names,
            catalog_secret_name=self._catalog_secret_name,
        )
        manifest = degraded.manifest
        # The one admission guard that cannot live in ``_pod`` with the other two: the collision it
        # refuses is defined against the env's ``repo``, which ``_pod`` is not handed. It runs ahead
        # of every builder below because two of them would otherwise realize the collision —
        # ``_worker_env``'s ``repo_dirs`` and ``_shared_repo_mounts``' overmount of the primary
        # checkout. The create path calls it earlier too, before provisioning; it is pure.
        validate_primary_repo_path(manifest, repo)
        profile = self._config.profile(manifest.profile)
        return ComposedEnv(
            config_map=self._env_config_map(env_id, repo, manifest, profile),
            secret=self._control_secret(env_id, control_token, self_action_token),
            service=self._service(env_id, manifest),
            front_services=self._front_services(env_id, manifest),
            pod=self._pod(
                env_id,
                manifest,
                profile,
                name,
                kubeconfigs=self._kubeconfig_projections(manifest, catalog_names),
            ),
            # Carried OUT of composition rather than recorded from inside it: only a real bring-up
            # may file against the env's startup-issues list, and the composer cannot tell which
            # caller it has. See ``ComposedEnv.issues``.
            issues=degraded.issues,
        )

    def compose_recovery(
        self,
        env_id: str,
        repo: str,
        control_token: str,
        self_action_token: str,
        name: str | None,
    ) -> ComposedEnv:
        """Compose the env's objects from the constant floor (:func:`recovery_manifest`) — the pod a
        bring-up applies when it refuses the env's own configuration (slice 151, R3).

        Composed with an **empty** catalog-name set, not with the live one: resolving the catalog is
        exactly what one of the faults routed here is, so the floor references NO key of the catalog
        Secret — not the operator's declarations (it names none) and not the controller's own
        kubeconfigs, which the empty set drops (:meth:`_kubeconfig_projections`). A pod holding a
        non-optional volume out of a Secret that may not exist would be created and then never
        started by the kubelet, in the one case the floor exists for. That is what makes the
        recovery pod identical whatever the catalog happens to hold — or fail to."""
        return self.compose(
            env_id,
            repo,
            recovery_manifest(repo),
            control_token,
            self_action_token,
            name,
            catalog_names=frozenset(),
        )

    # --- env.json ConfigMap (the worker input contract) -------------------------------

    def _worker_env(
        self, env_id: str, repo: str, manifest: Manifest, profile: ProfileConfig
    ) -> WorkerEnvConfig:
        # Composed on EVERY env: the tunnel is not gated on a profile capability list, matching
        # ``claude_code`` below, which was always unconditional. ``codeTunnel`` stays OPTIONAL on
        # the wire — the worker's 409 capability-unavailable remains the right answer to an env
        # config carrying no block, which the schema still permits; the controller just never
        # composes one.
        auto_start = (
            manifest.code_tunnel.auto_start
            if manifest.code_tunnel is not None
            else profile.code_tunnel.auto_start
        )
        tunnel = WorkerCodeTunnel(auto_start=auto_start, tunnel_name=short_tunnel_name(env_id))
        # Present-flags carry exactly the effective grants used to gate the write-file
        # projection, so the worker never lists a kubeconfig the pod did not mount (D085).
        effective_dev, effective_prd = self._effective_grants(manifest)
        # The env's repo directories in clone order: the primary repo's dir name (from the
        # single source the controller actually checks out into — never re-split here, so it
        # can't drift) then each extra's path verbatim. The worker uses these for launch-cwd
        # candidate discovery; it still never clones (D045).
        repo_dirs = [repo_dir_name(repo)] + [extra.path for extra in manifest.repos]
        return WorkerEnvConfig(
            env_id=env_id,
            cwd=manifest.cwd,
            repo_dirs=repo_dirs,
            github=WorkerGithub(level=manifest.capabilities.github),
            code_tunnel=tunnel,
            # Profile-only (never per-manifest), set explicitly so a profile's `true` reaches the
            # worker rather than riding the contract's always-`false` default.
            claude_code=WorkerClaudeCode(auto_start=profile.claude_code.auto_start),
            preamble=WorkerPreamble(instructions=manifest.preamble.instructions),
            instruction_sections=self._instruction_sections(manifest),
            packages=manifest.packages,
            setup=manifest.setup,
            kube_dev_write=effective_dev,
            kube_prd_write=effective_prd,
            # The same two-key gate the pod shape reads (slice 140), so the flag the worker's
            # rendered CLAUDE.md keys its builder guidance off is true exactly where a builder
            # container exists — never off the manifest key alone.
            image_builder=self._image_builder(manifest) is not None,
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
        field — is a selector's source. A single ordered pass over ``_catalog_tools`` (indexing the
        resolved toolchains by ``use``) keeps inline tools and selectors in authored order, and
        drops a selector naming no catalog toolchain from the loop and the index together. Empty
        (``""``) instructions contribute NO entry."""
        sections: list[InstructionSection] = []
        for name, _expose in _normalized_services(manifest):
            instructions = self._config.services[name].instructions
            if instructions:
                sections.append(InstructionSection(name=name, instructions=instructions))
        selected = dict(_selected_toolchains(manifest, self._config))
        for entry in _catalog_tools(manifest, self._config):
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
        self, env_id: str, repo: str, manifest: Manifest, profile: ProfileConfig
    ) -> dict[str, Any]:
        env_json = self._worker_env(env_id, repo, manifest, profile).model_dump_json(
            by_alias=True
        )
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
        convention ``_normalized_tools`` / the tool-sidecars annotation use). Every entry ALWAYS
        carries ``execSocket`` (where that container's exec daemon listens, as the DEV container
        sees it) + ``skipParityChecks`` (the run property, defaulting to ``False``);
        ``activationWrapper`` is added ONLY when the tool declares one (omitted entirely
        otherwise — never ``null``, never ``[]``). Written for EVERY
        tool (not just wrapper-declaring ones); the whole map is ``{}`` when composition emits no
        tool sidecar at all — a manifest declaring no ``tools``, or one whose every entry is a
        selector dropped for naming no catalog toolchain. The channel-object keys mirror the catalog
        authoring keys 1:1.

        ``execSocket`` is what makes a container reachable (slice 125): ``cexec`` refuses a target
        with no socket before it dials anything, so this map must carry an entry for exactly the
        containers that get a daemon — which is exactly the containers this fold emits. Service and
        samba sidecars are not in it and are not reachable."""
        activation: dict[str, dict[str, Any]] = {}
        for entry in _tool_parity_entries(manifest, self._config):
            value: dict[str, Any] = {
                "execSocket": _exec_socket_paths(
                    entry.name, self._config.storage.home_uid, isolated=False
                )[1],
                "skipParityChecks": entry.skip_parity_checks,
            }
            if entry.activation_wrapper is not None:
                value["activationWrapper"] = entry.activation_wrapper
            activation[entry.name] = value
        return activation

    # --- per-env control-token Secret --------------------------------------------------

    def _control_secret(
        self, env_id: str, control_token: str, self_action_token: str
    ) -> dict[str, Any]:
        # The per-env Secret carries BOTH per-env credentials: the surface-③ worker control token
        # and the surface-① self-action token (distinct keys, never interchanged — slice 039, D102).
        return {
            "apiVersion": "v1",
            "kind": "Secret",
            "metadata": self._meta(naming.control_secret_name(env_id), env_id),
            "type": "Opaque",
            "stringData": {
                "controlToken": control_token,
                "selfActionToken": self_action_token,
            },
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
        # Toolchain exposed ports mirror the services branch (slice 054): <toolchain>-<port> naming,
        # the type read from the toolchain catalog's ``ports`` (default tcp). A toolchain exposing
        # nothing adds nothing, and a dropped selector is absent from both the loop and the map.
        selected = dict(_selected_toolchains(manifest, self._config))
        for name, expose, is_selector in _normalized_tools(manifest, self._config):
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

    def _pod(
        self,
        env_id: str,
        manifest: Manifest,
        profile: ProfileConfig,
        name: str | None,
        *,
        kubeconfigs: list[_KubeconfigProjection],
    ) -> dict[str, Any]:
        # ``kubeconfigs`` is compose()'s one resolution of the catalog-backed kubeconfig files
        # (:meth:`_kubeconfig_projections`), threaded to the volume builder and to every mount
        # builder that lands them, so the pod cannot mount a file it has no volume for (D085).
        uid = self._config.storage.home_uid
        # Resolve the toolchain selectors ONCE up front, before any config.toolchains[...]
        # dereference in the emission loop. A selector naming no catalog toolchain is already gone
        # from both this map and the emission loop below (_catalog_tools), so neither can produce a
        # KeyError/500 (D115).
        selected = dict(_selected_toolchains(manifest, self._config))
        self._reject_reserved_tool_names(manifest, profile)
        # Reject an unrealizable home_overlays entry at the compose seam so the SYNC path (which
        # composes a candidate but never calls ensure_env) surfaces it as a 422 (D096/D115). The
        # CREATE path also calls this earlier in _bring_up, before provisioning — calling the pure
        # validator twice is harmless.
        validate_home_overlays(manifest, self._config)
        # Reject an unrealizable shared-repo url/slug (unparseable url, unsafe slug, duplicate
        # slug/path) at the same compose seam (D122), so the sync path surfaces it as a 422 and the
        # create path fails before ensure_env clones. Runs BEFORE _normalized_shared_repos is read
        # in _volumes/_dev_mounts/the annotation, so those never see an unparseable url.
        validate_shared_repos(manifest, self._config)
        init_containers = [
            self._service_sidecar(name) for name, _ in _normalized_services(manifest)
        ]
        for entry in _catalog_tools(manifest, self._config):
            if isinstance(entry, ToolchainSelector):
                init_containers.append(
                    self._toolchain_sidecar(
                        env_id, manifest, entry.use, selected[entry.use], kubeconfigs
                    )
                )
            else:
                init_containers.append(
                    self._tool_sidecar(env_id, manifest, entry, kubeconfigs)
                )
        # The Samba /work sidecar (D139), gated on the config block: appended AFTER the service/tool
        # sidecars and BEFORE home-seed so home-seed stays the always-last init container.
        if self._config.samba is not None:
            init_containers.append(self._samba_sidecar(manifest))
        # The image builder (slice 140), gated on the chart block AND the manifest opt-in: appended
        # after samba and, like it, before home-seed — which stays the last init container.
        builder = self._image_builder(manifest)
        if builder is not None:
            init_containers.append(self._image_builder_sidecar(builder))
        init_containers.append(self._home_seed_init(profile))
        meta = self._meta(naming.pod_name(env_id), env_id)
        # M2 (D122): EVERY controller-internal pod annotation goes into ONE merged dict — the two
        # conditional ones below inserted only when their list is non-empty. A second whole-dict
        # re-assign would clobber the tools key (→ _tool_names ∅ → a tool misclassified as a catalog
        # sidecar → silent restart-fingerprint corruption), so build a single ``annotations`` dict
        # and set meta["annotations"] exactly once.
        #
        # The deployment stamp (D156) is UNCONDITIONAL — every env pod self-identifies the
        # deployment that composed it, so the boot roll can tell a stale worker from a current one
        # (the id is never empty, so there is no "omit when blank" case). It goes on the POD only —
        # _meta() is shared by every per-env object, and nothing reads the stamp off any other one.
        annotations: dict[str, str] = {DEPLOYMENT_ID_ANNOTATION: self._deployment_id}
        # Self-identify the tool sidecars so the restart fingerprint can tell them apart from
        # catalog-service sidecars (both are non-fixed init containers — D6). Built from EFFECTIVE
        # names (a selector's ``use``). Both the members AND the emit gate read the COMPOSED tool
        # list, never ``manifest.tools``: the annotation states which sidecars this pod carries, so
        # a manifest whose only entry is a dropped selector must omit it entirely rather than
        # announce a container that was never emitted.
        tool_names = [name for name, _, _ in _normalized_tools(manifest, self._config)]
        if tool_names:
            annotations[TOOL_SIDECARS_ANNOTATION] = ",".join(tool_names)
        shared_repos = self._normalized_shared_repos(manifest)
        if shared_repos:
            # Self-identify the shared-repo mounts so the restart fingerprint gains a shared_repos
            # member (D122): sorted ``"<mount path>=<repo-slug>"`` pairs, read order-independently.
            annotations[SHARED_REPOS_ANNOTATION] = ",".join(
                sorted(f"{path}={slug}" for path, slug, _url, _ref in shared_repos)
            )
        meta["annotations"] = annotations
        containers = [self._dev_container(env_id, manifest, profile, name, kubeconfigs)]
        # The ONE seam every container builder converges on (six of them, four of which never write
        # a ``resources`` key themselves — it rides in from the config/contract raw dict). Zeroing
        # here rather than per-builder means no builder can ship a request-booking container by
        # omission: a memory limit with no explicit request books 0 (D124), always.
        for container in (*init_containers, *containers):
            _zero_memory_request(container)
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
                "volumes": self._volumes(env_id, manifest, kubeconfigs),
            },
        }

    def _reject_reserved_tool_names(
        self, manifest: Manifest, profile: ProfileConfig
    ) -> None:
        """A tool name must not collide with a controller-emitted container name (CT-04/CT-08).

        The reserved set is *derived* from the names the composer actually emits: the profile's
        dev container name (read via ``.get("name")`` — ``main_container`` is an unvalidated dict
        per ``config.py``, and ``_dev_container`` never sets a name itself, so a name-less profile
        simply contributes no dev-name entry rather than raising ``KeyError``) plus the home-seed
        init name. Tool-vs-tool / tool-vs-service collisions are already rejected at the slice-016
        contract layer, so service-sidecar names are deliberately NOT in this set."""
        reserved = {
            name
            for name in (profile.main_container.get("name"), HOME_SEED_NAME)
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
        # Walks the COMPOSED tool list: a selector dropped for naming no catalog toolchain emits no
        # container, so it has no name to collide with one the composer does emit. "Dropped" means
        # it disappears (A9) — it must not be able to fail the environment it is no longer part of.
        for name, _expose, _is_selector in _normalized_tools(manifest, self._config):
            if name in reserved:
                raise ManifestInvalid(
                    f"tool name {name!r} collides with a reserved container name"
                )

    def _dev_container(
        self,
        env_id: str,
        manifest: Manifest,
        profile: ProfileConfig,
        name: str | None,
        kubeconfigs: list[_KubeconfigProjection],
    ) -> dict[str, Any]:
        container = dict(profile.main_container)  # the profile's k8s container spec (D030)
        container["args"] = [WORKER_BINARY]
        container["env"] = self._dev_env(env_id, manifest, profile, name)
        container["ports"] = [{"containerPort": CONTROL_PORT, "name": "control"}] + [
            {"containerPort": p.port, "name": p.name} for p in manifest.ports
        ]
        container["readinessProbe"] = {
            "httpGet": {"path": "/readyz", "port": CONTROL_PORT},
            "initialDelaySeconds": 5,
            "periodSeconds": 5,
            "failureThreshold": 60,
        }
        container["volumeMounts"] = self._dev_mounts(manifest, kubeconfigs)
        return container

    def _dev_env(
        self, env_id: str, manifest: Manifest, profile: ProfileConfig, name: str | None
    ) -> list[dict[str, Any]]:
        """The dev container's env list: the platform block below, then the merged
        profile+manifest user `env` (D167), then the manifest's catalog secret refs.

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
        ]
        # Where the ``kaniko`` client finds the builder's socket (slice 140). OMITTED entirely when
        # the environment composes no builder — the client reads its ABSENCE as "this environment
        # has no image builder" and says so, rather than statting a path and guessing.
        if self._image_builder(manifest) is not None:
            env.append(
                {
                    "name": IMAGE_BUILDER_SOCKET_ENV_VAR,
                    "value": _exec_socket_paths(
                        IMAGE_BUILDER_CONTAINER_NAME, self._config.storage.home_uid, isolated=True
                    )[1],
                }
            )
        # The optional display name, delivered as a plain value var paralleling
        # KUBECODER_ENVIRONMENT_ID (slice 052, A2a). OMITTED entirely when unset — never an
        # empty-string value — so the worker leaves the runtime name file absent (CT-06).
        if name is not None:
            env.append({"name": "KUBECODER_ENVIRONMENT_NAME", "value": name})
        # GH_TOKEN by github level, projected from the ESO catalog (D031).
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
            {"name": "work", "mountPath": "/work"},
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
            # A per-pod writable emptyDir at /etc/claude-code (D137), where the worker renders the
            # per-env Claude preamble as Claude Code's system-level memory (/etc/claude-code/
            # CLAUDE.md). /etc is root-owned and the dev container is non-root, so the worker needs
            # this writable mount. Dev-container-only, writable, no subPath. The volume is in
            # _volumes.
            {"name": ETC_CLAUDE_CODE_VOLUME_NAME, "mountPath": ETC_CLAUDE_CODE_MOUNT_PATH},
        ]
        return (
            base
            + self._home_stack_mounts(manifest, kubeconfigs)
            + self._shared_runtime_mounts()
            + self._shared_repo_mounts(manifest)
            + self._image_builder_socket_mount(manifest)
        )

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
                "mountPath": _build_tool_socket_dev_dir(IMAGE_BUILDER_CONTAINER_NAME),
            }
        ]

    def _normalized_shared_repos(
        self, manifest: Manifest
    ) -> list[tuple[str, str, str, str | None]]:
        """Each ``shared`` extra as ``(mount_path, repo_slug, url, ref)`` (D122). ``repo_slug`` is
        the SINGLE :func:`gitclient.repo_slug` derivation (m4), so the composed hostPath (via
        ``layout.shared_repo_rel_path``) equals ``storage.shared_repo_dir`` for the same url and the
        clone the pod mounts is exactly the one the controller populated. Assumes the urls already
        validated — ``validate_shared_repos`` runs first in ``_pod`` — so ``repo_slug`` never raises
        here on the compose paths."""
        return [
            (extra.path, repo_slug(extra.url), extra.url, extra.ref)
            for extra in manifest.repos
            if extra.shared
        ]

    def _shared_repo_mounts(self, manifest: Manifest) -> list[dict[str, Any]]:
        """Overmount each shared clone at ``/work/<path>`` (D122), over the per-env ``work``
        hostPath — the operator-chosen manifest ``path`` becomes visible as the project's ONE shared
        working tree. Carried by EVERY container class that mounts ``/work``: the dev container,
        each tool/toolchain parity sidecar and the samba share, in each case after that container's
        own ``/work`` mount, so the path resolves the checkout wherever ``/work`` is visible over
        the empty dir the per-env ``work`` volume holds there. The volume (hostPath
        ``<host>/<slug>/repos/<repo-slug>``) is added by :meth:`_volumes`; the clone is populated
        before the pod starts (CT-06)."""
        return [
            {"name": _shared_repo_volume(slug), "mountPath": f"/work/{path}"}
            for path, slug, _url, _ref in self._normalized_shared_repos(manifest)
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
        # into it) — projected by reference from the ESO catalog (D085/D031), so extending it to a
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
        into a ``cexec`` session is the worker's mirror). Service sidecars + init containers get
        neither."""
        uid = self._config.storage.home_uid
        return [
            {"name": SHARED_TMP_VOLUME, "mountPath": "/tmp"},
            {"name": RUN_USER_VOLUME, "mountPath": f"/run/user/{uid}"},
        ]

    def _volumes(
        self, env_id: str, manifest: Manifest, kubeconfigs: list[_KubeconfigProjection]
    ) -> list[dict[str, Any]]:
        host = self._config.storage.zfs_host_path
        # The env's nested storage root ``<host>/<slug>/envs/<hash>`` — the SAME layout derivation
        # storage provisions, so the pod's hostPaths and the provisioned dirs cannot drift (D122).
        env_root = f"{host}/{layout.env_rel_path(env_id)}"
        volumes = [
            # The worker ship image as a k8s ImageVolume (the kubelet distributes its root; D121),
            # mounted read-only at /opt/kubecoder/bin. ``pullPolicy`` is a field of the volume's
            # ``ImageVolumeSource`` — a different API surface from a container's ``imagePullPolicy``
            # (CONFIG_IMAGE_PULL_POLICY) — set to ``Always`` for the same interim reason (D145,
            # slice 100): the reference floats on a mutable tag and a rebuild must reach env pods.
            # Slice 011 left it reference-only because the tag was the literal ``:latest``, whose
            # kubelet default already yields ``Always``; the HelmCharts dev/prd split moved the
            # worker to ``dev-latest``/``prd-latest``, which the implicit-``Always`` rule does NOT
            # match, so without this the volume resolves ``IfNotPresent`` and never re-pulls a
            # cached tag on the single shared node (D044) — worker fixes stay invisible (card 304).
            # This folds both ImageVolumes into slice-100's Always set, which had carved them out by
            # name on that now-false premise; same sunset (version pinning lands, D145).
            {
                "name": WORKER_VOLUME_NAME,
                "image": {"reference": self._config.images.worker, "pullPolicy": "Always"},
            },
            # The vsix ship image, a third ImageVolume carrying ``extension.vsix`` at its root and
            # nothing else (D095). Same explicit ``pullPolicy: Always`` as the two above, for the
            # same reason (see there): its reference floats on a mutable stage tag.
            {
                "name": VSIX_VOLUME_NAME,
                "image": {"reference": self._config.images.vsix, "pullPolicy": "Always"},
            },
            {"name": "env-config", "configMap": {"name": naming.env_config_map_name(env_id)}},
            _host_path("work", f"{env_root}/work"),
            # The worker's private state dir, hostPath under <env-id>/state (D099 / slice 044).
            _host_path("state", f"{env_root}/state"),
            # A per-pod emptyDir for the worker's /run/kubecoder/env-name (slice 052), mounted
            # writable on the dev container (_dev_mounts) and read-only on every tool-parity
            # sidecar (_sidecar_parity_mounts, slice 119).
            {"name": RUN_KUBECODER_VOLUME_NAME, "emptyDir": {}},
            # A per-pod ephemeral emptyDir where the worker renders the per-env Claude preamble as
            # Claude Code's system-level memory at /etc/claude-code/CLAUDE.md (D137), mounted at
            # ETC_CLAUDE_CODE_MOUNT_PATH on the dev container only (see _dev_mounts). Per-pod +
            # unshared, mirroring run-kubecoder — the preamble is per-env, re-rendered every start.
            {"name": ETC_CLAUDE_CODE_VOLUME_NAME, "emptyDir": {}},
            # Shared per-pod /tmp + /run/user/<uid> scratch (D117/A5), mounted into the dev
            # container AND every tool sidecar (see _shared_runtime_mounts). Plain emptyDirs — no
            # medium, sizeLimit, or mode (every container runs as uid home_uid under fsGroup).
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
        # The image builder's exec socket (slice 140). A dedicated emptyDir holding nothing else:
        # handing the builder the SHARED runtime emptyDir to get a socket would undo the mount-set
        # confinement that is this container's whole point. Reaches exactly two containers — the
        # builder that binds and the dev container that dials.
        if self._image_builder(manifest) is not None:
            volumes.append(
                {"name": _exec_socket_volume(IMAGE_BUILDER_CONTAINER_NAME), "emptyDir": {}}
            )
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
        # distributes it); it carries the same explicit ``pullPolicy: Always`` as the worker
        # ImageVolume above, for the same reasons (see there) — the implicit-``Always`` premise
        # slice 011 relied on no longer holds once the reference can float on a non-literal
        # ``:latest`` tag, so the policy is set explicitly rather than left to the kubelet default.
        volumes.append(
            {
                "name": _overlay_volume(LOCAL_OVERLAY_DIRNAME),
                "image": {"reference": self._config.images.local_home, "pullPolicy": "Always"},
            }
        )
        # Per-pod emptyDir home overlays (``.kube``): ephemeral, so nothing under them survives a
        # restart or reaches the shared home, and writable by the env uid under the pod's fsGroup.
        for dirname in HOME_OVERLAY_DIRS:
            volumes.append({"name": _overlay_volume(dirname), "emptyDir": {}})
        # Per-env persistent overlays: a durable hostPath under ``<env-id>/home/<dir>`` (not an
        # emptyDir, not the shared home), so caches/server trees survive a pod restart (D096).
        # Same list ``storage.ensure_env`` provisions + chowns, so the dirs match (single source).
        for dirname in persistent_overlay_dirs(manifest, self._config):
            volumes.append(
                _host_path(_overlay_volume(dirname), f"{env_root}/home/{dirname}")
            )
        # Per-file kubeconfig Secret volumes, each selecting exactly its catalog key from the
        # ESO catalog Secret (NOT optional → a missing key fails the pod loud, D-A2/D031 — which is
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
        # the per-env work volume. The name is ``sharedrepo-<repo-slug>`` (NOT a ``shared-`` prefix
        # — that would false-match SHARED_TMP_VOLUME in the fingerprint). Same layout derivation as
        # storage.shared_repo_dir, so the mount source is exactly what the controller cloned (m4).
        for _path, slug, _url, _ref in self._normalized_shared_repos(manifest):
            volumes.append(
                _host_path(
                    _shared_repo_volume(slug),
                    f"{host}/{layout.shared_repo_rel_path(env_id, slug)}",
                )
            )
        # One ``medium: Memory`` emptyDir per tool/toolchain that declares ``shm_size`` (D117),
        # mounted at /dev/shm on ONLY that sidecar (see _sidecar_parity_mounts). Additive + pod-
        # lifetime; no filtered view drives a delete.
        volumes.extend(self._shm_volumes(manifest))
        return volumes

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

    def _home_seed_init(self, profile: ProfileConfig) -> dict[str, Any]:
        """Seed the three shell dotfiles from the **image's** home into the shared home, once
        (D116).

        Runs the dev image but does **not** mount the shared home over ``/home/<user>`` — it is
        mounted aside at ``/shared-home`` — so the image's originals aren't shadowed. Copies each of
        ``.bashrc``/``.profile``/``.bash_logout`` into the shared home **only when the shared home
        does not already have that file**, so a user-edited dotfile is never clobbered (the old
        ``cp -a`` overwrote every start; that is what makes slice 052's prompt snippet durable). No
        overlay-copy step: no home overlay is image-seeded — the per-pod ``HOME_OVERLAY_DIRS``
        emptyDirs start empty by design and ``.local`` arrives as an ImageVolume. Runs as root so
        ``cp -a`` can preserve times/ownership onto the shared-home mountpoint; the copied files
        keep the image's ownership (uid 1000)."""
        home = self._config.storage.home_path
        dotfiles = " ".join(HOME_DOTFILES)
        script = (
            "set -eu\n"
            f"for f in {dotfiles}; do\n"
            f'  if [ -f "{home}/$f" ] && [ ! -f "{_SHARED_HOME_STAGE}/$f" ]; then\n'
            f'    cp -a "{home}/$f" "{_SHARED_HOME_STAGE}/$f"\n'
            "  fi\n"
            "done\n"
        )
        return {
            "name": HOME_SEED_NAME,
            "image": profile.main_container["image"],
            # Declared here, not inherited: this init copies only ``image`` out of the profile's raw
            # dict, so a policy the chart writes on ``mainContainer`` never reaches it.
            "imagePullPolicy": CONFIG_IMAGE_PULL_POLICY,
            # Run as root so `cp -a` can preserve times/ownership onto the shared-home mountpoint
            # (uid 1000 can't utime it → "Operation not permitted"). The copied files keep the
            # image's ownership (uid 1000), so the main container still owns them.
            "securityContext": {"runAsUser": 0},
            "command": ["sh", "-c", script],
            "volumeMounts": [{"name": HOME_VOLUME_NAME, "mountPath": _SHARED_HOME_STAGE}],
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
        # The declared catalog secrets — the ONE thing this composer injects into an otherwise
        # verbatim service container. Appended after the catalog's own ``env`` entries; every key is
        # known present, because a service declaring one the catalog lacks was dropped whole by
        # ``degrade_catalog_names`` before composition reached here.
        if service.secrets:
            env = list(container.get("env", []))
            env.extend(
                self._catalog_ref(env_var, key) for env_var, key in service.secrets.items()
            )
            container["env"] = env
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
            # ``config.samba`` carries no raw container dict, so the policy is declared here.
            "imagePullPolicy": CONFIG_IMAGE_PULL_POLICY,
            "restartPolicy": "Always",  # native sidecar
            # Override the pod-level env uid: smbd binds the privileged 445 and the init script runs
            # useradd/smbpasswd (mirrors _home_seed_init's runAsUser:0 override precedent).
            "securityContext": {"runAsUser": 0},
            "ports": [{"containerPort": SAMBA_PORT, "name": SAMBA_PORT_NAME}],
            # The dedicated samba-only credential Secret, projected by reference (D031). No `env`
            # list: the init script reads PASSWORD_pvginkel from this envFrom (chart-side key).
            "envFrom": [{"secretRef": {"name": samba.credential_secret}}],
            "volumeMounts": [
                # /work read-write (no readOnly key) — the ONLY env data samba shares.
                {"name": "work", "mountPath": "/work"},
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
            # ``config.kaniko`` carries no raw container dict, so the policy is declared here.
            "imagePullPolicy": CONFIG_IMAGE_PULL_POLICY,
            "restartPolicy": "Always",  # native sidecar
            "securityContext": {"runAsUser": 0},
            "command": [
                *_exec_daemon_command(
                    BUILD_TOOL_BUILD_DAEMON_BINARY,
                    _exec_socket_paths(
                        IMAGE_BUILDER_CONTAINER_NAME,
                        self._config.storage.home_uid,
                        isolated=True,
                    )[0],
                ),
                *builder.executor_flags,
            ],
            "workingDir": BUILD_TOOL_SOCKET_DIR,
            "volumeMounts": [
                {
                    "name": WORKER_VOLUME_NAME,
                    "mountPath": BUILD_TOOL_WORKER_MOUNT_PATH,
                    "readOnly": True,
                },
                {
                    "name": _exec_socket_volume(IMAGE_BUILDER_CONTAINER_NAME),
                    "mountPath": BUILD_TOOL_SOCKET_DIR,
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
        the dev container does, not the empty dir under it), and — when the tool/toolchain declares
        ``shm_size`` — its own ``/dev/shm`` Memory emptyDir. A tool sidecar mounting these resolves
        the same identity, ``HOME``, home contents, and ``/tmp`` + socket namespace as the dev
        container, differing only by the image's binaries. Since slice 125 it also mounts the worker
        ship ImageVolume at the SAME ``/opt/kubecoder/bin`` the dev container uses (D121) — that is
        where the exec daemon it runs as its container command comes from. The remaining
        dev-container-exclusive mounts (``env-config``, ``state``, ``/etc/claude-code``, the vsix
        ImageVolume) are NOT here."""
        mounts: list[dict[str, Any]] = [
            # The worker ship image, read-only at the same path the dev container mounts it: the
            # sidecar's container command is EXEC_DAEMON_BINARY out of this volume.
            {"name": WORKER_VOLUME_NAME, "mountPath": WORKER_BIN_DIR, "readOnly": True},
            {"name": "work", "mountPath": "/work"},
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
        (they point into ``/etc/kubecoder``, which tool sidecars do not mount) and
        ``KUBECODER_ENVIRONMENT_NAME`` (stale by construction — baked into the pod spec, it can
        never learn a rename; the live name is the worker-maintained /run/kubecoder/env-name
        file, which the sidecar mounts read-only via the parity stack (slice 119); the var's
        absence is also what keeps a rename fingerprint-neutral). The block IS fingerprinted —
        only the parity ``HOME`` is excluded (``restart_fingerprint.HOME_ENV_VAR``) — and that is
        the migration mechanism: a running pod whose spec lacks the block trips a ``tools`` delta,
        and the restart it asks for installs it."""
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
                _exec_socket_paths(tool.name, self._config.storage.home_uid, isolated=False)[0],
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
        return container

    def _toolchain_sidecar(
        self,
        env_id: str,
        manifest: Manifest,
        name: str,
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
        startup), so the composed daemon argv is the only command in play. Inherits the pod-level
        uid (no per-container ``runAsUser``)."""
        container = dict(toolchain.container)
        container["name"] = name  # overwrite — the raw dict may omit/differ
        container["restartPolicy"] = "Always"  # native sidecar
        container["command"] = _exec_daemon_command(
            EXEC_DAEMON_BINARY,
            _exec_socket_paths(name, self._config.storage.home_uid, isolated=False)[0],
        )
        # Keep today's ordering: the raw dict's declared volumeMounts stay PREPENDED to the parity
        # stack (the parity tests compare a name→path map, so order is not load-bearing).
        container["volumeMounts"] = list(container.get("volumeMounts", [])) + (
            self._sidecar_parity_mounts(manifest, name, toolchain.shm_size, kubeconfigs)
        )
        container["env"] = self._tool_sidecar_env(
            env_id, name, list(container.get("env", []))
        )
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

    def _kubeconfig_projections(
        self, manifest: Manifest, catalog_names: frozenset[str]
    ) -> list[_KubeconfigProjection]:
        """The kubeconfig files to project for this env: the base ``config``, plus a write file per
        effective grant — each one **only if the composition's catalog-name set offers its key**.
        Resolved ONCE per compose and handed to the volume and mount builders, so a volume always
        has its matching subPath mount and vice-versa (D085).

        Each lands inside the per-pod ``KUBE_OVERLAY_DIRNAME`` emptyDir the home stack mounts
        first, so the dir's file set equals the projected set on every start — the file for an
        ungranted cluster is absent, not a zero-byte stub.

        The catalog-key gate is what makes the RECOVERY floor composable (slice 151, R3): these
        volumes are plain non-``optional`` Secret volumes selecting a key out of the ESO catalog
        Secret, and an unreadable catalog is one of the faults that routes an env INTO recovery — so
        a floor that projected them would be created and then held in ``ContainerCreating`` forever
        by the kubelet's failed mount, in exactly the case the floor exists for.
        :meth:`compose_recovery` composes against an empty set and mounts no kubeconfig at all.
        For the two live resolutions (:meth:`catalog_names`, at the bring-up and sync seams) the set
        always contains :data:`REQUIRED_CATALOG_KEYS` — a catalog missing one raises rather than
        answering — so the gate changes nothing there."""
        home = self._config.storage.home_path
        kube = f"{home}/{KUBE_OVERLAY_DIRNAME}"
        projections = [
            _KubeconfigProjection(
                catalog_key=KUBECONFIG_BASE_KEY,
                abs_path=f"{kube}/{KUBECONFIG_BASE_FILE}",
                basename=KUBECONFIG_BASE_FILE,
                volume_name=KUBECONFIG_BASE_KEY,
            )
        ]
        effective_dev, effective_prd = self._effective_grants(manifest)
        if effective_dev:
            projections.append(
                _KubeconfigProjection(
                    catalog_key=KUBECONFIG_DEV_WRITE_KEY,
                    abs_path=f"{kube}/{KUBECONFIG_DEV_WRITE_FILE}",
                    basename=KUBECONFIG_DEV_WRITE_FILE,
                    volume_name=KUBECONFIG_DEV_WRITE_KEY,
                )
            )
        if effective_prd:
            projections.append(
                _KubeconfigProjection(
                    catalog_key=KUBECONFIG_PRD_WRITE_KEY,
                    abs_path=f"{kube}/{KUBECONFIG_PRD_WRITE_FILE}",
                    basename=KUBECONFIG_PRD_WRITE_FILE,
                    volume_name=KUBECONFIG_PRD_WRITE_KEY,
                )
            )
        return [proj for proj in projections if proj.catalog_key in catalog_names]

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
    """Map one logical port to its k8s Service ``spec.ports`` entries, taking the PortType → L4
    expansion from the contracts export :func:`port_type_l4_protocols` (D134, export-not-copy): a
    single-protocol port keeps its plain ``base_name``; a ``tcp/udp`` port yields two entries on the
    same port number named ``<base>-tcp`` / ``<base>-udp`` (k8s requires unique names when >1), in
    the export's order. Every entry carries an explicit ``protocol``."""
    protocols = port_type_l4_protocols(port_type)
    if len(protocols) == 1:
        return [{"name": base_name, "port": port, "targetPort": port, "protocol": protocols[0]}]
    return [
        {
            "name": f"{base_name}-{protocol.lower()}",
            "port": port,
            "targetPort": port,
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


def _normalized_services(manifest: Manifest) -> list[tuple[str, list[int]]]:
    result: list[tuple[str, list[int]]] = []
    for entry in manifest.services:
        if isinstance(entry, ServiceSelector):
            result.append((entry.use, list(entry.expose)))
        else:
            result.append((entry, []))
    return result


def _catalog_tools(
    manifest: Manifest, config: ControllerConfig
) -> list[ManifestTool | ToolchainSelector]:
    """The ``tools`` entries composition builds from: the manifest's list with every selector whose
    ``use`` names no ``config.toolchains`` entry **removed**.

    THE single chokepoint for the unknown-``use`` degrade, and the reason it is a filter over the
    entries rather than a check at each dereference. A toolchain contributes artifacts across seven
    call sites — sidecar, overlay dirs, Service ports, volumes, activation map, instruction section,
    annotation member — and four of those sites index the
    resolved ``{use: ToolchainConfig}`` map from a loop over the entries. Drop a name from the map
    while a loop still yields it and the result is a raw ``KeyError``, which ``sync_service`` does
    not map: an unhandled 500. Filtering the entry list itself is what makes those two halves
    incapable of disagreeing — every walk below is derived from this one, so a dropped selector is
    invisible to all of them at once.

    It is also why the drop does NOT live in :func:`degrade_catalog_names` with the other three
    names. That function's degraded manifest reaches composition only through ``compose``'s rebind,
    and the create path resolves toolchains BEFORE ``compose`` is called —
    ``validate_home_overlays`` and ``persistent_overlay_dirs`` in ``_bring_up``, the latter feeding
    ``storage.ensure_env``. A
    drop confined to ``compose`` would still mkdir the ``home/<dir>`` overlay of a toolchain the pod
    never gets. This placement is the only one where the disk and the pod cannot disagree.

    The environment **starts**; the warning naming the dropped selector is filed once per attempt by
    :func:`degrade_catalog_names` (A9 — all four catalog-backed manifest names degrade alike)."""
    return [
        entry
        for entry in manifest.tools
        if not isinstance(entry, ToolchainSelector) or entry.use in config.toolchains
    ]


def _normalized_tools(
    manifest: Manifest, config: ControllerConfig
) -> list[tuple[str, list[int], bool]]:
    """Fold every composed ``tools`` entry to ``(effective_name, expose, is_selector)`` — the
    toolchain counterpart of :func:`_normalized_services` (slice 054).

    A ``ToolchainSelector``'s effective name is its ``use`` (its expose is the selector's; it IS a
    selector); an inline ``ManifestTool``'s effective name is its ``name`` (no expose; NOT a
    selector). Callers that need only the catalog selectors filter on the ``is_selector`` flag;
    callers that need every effective pod-container name (the reserved-name check, the annotation)
    walk the whole list. A bare-selector entry (no ``.name``/``.image``) never reaches a
    ManifestTool-shaped read.

    Walks :func:`_catalog_tools`, not ``manifest.tools``, so a dropped selector contributes no
    effective name anywhere: no annotation member, and no reserved-name candidate — a toolchain the
    pod does not get cannot collide with a container the composer does emit."""
    result: list[tuple[str, list[int], bool]] = []
    for entry in _catalog_tools(manifest, config):
        if isinstance(entry, ToolchainSelector):
            result.append((entry.use, list(entry.expose), True))
        else:
            result.append((entry.name, [], False))
    return result


def _selected_toolchains(
    manifest: Manifest, config: ControllerConfig
) -> list[tuple[str, ToolchainConfig]]:
    """Resolve the manifest's toolchain selectors against the catalog (slice 054), in selector
    declaration order. A selector naming no catalog toolchain was already filtered out by
    :func:`_catalog_tools`, so the lookup here cannot miss and this function cannot raise.

    Both ``persistent_overlay_dirs`` and ``validate_home_overlays`` route through here, which is
    what carries the drop to the create path's pre-``compose`` provisioning as well as to the
    pod."""
    return [
        (entry.use, config.toolchains[entry.use])
        for entry in _catalog_tools(manifest, config)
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


def _tool_parity_entries(
    manifest: Manifest, config: ControllerConfig
) -> list[_ToolParityEntry]:
    """Resolve every ``tools`` entry once against the catalog to a :class:`_ToolParityEntry`
    (D117). An inline ``ManifestTool`` contributes its ``.name``/``.activation_wrapper``/
    ``.shm_size`` with the DEFAULT run property (``skip=False`` — an inline tool has no catalog run
    properties, RE-01); a ``ToolchainSelector`` contributes its ``.use`` + the resolved
    ``ToolchainConfig``'s attributes. The single fold
    ``_tool_activation_map`` and ``_shm_volumes`` consume — keyed by the same effective name
    ``cexec`` targets — in ``tools`` declaration order.

    Both the loop and the resolved map come from ``_catalog_tools``, so ``selected[use]`` cannot
    KeyError on a dropped selector: it is absent from both sides at once."""
    selected = dict(_selected_toolchains(manifest, config))
    entries: list[_ToolParityEntry] = []
    for entry in _catalog_tools(manifest, config):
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
    NOT a ``shared-`` prefix — that would false-match ``SHARED_TMP_VOLUME`` (``shared-tmp``) in a
    name-based classification; shared repos are classified via ``SHARED_REPOS_ANNOTATION`` instead.
    The slug is a validated DNS-1123 label ≤50 chars, so ``sharedrepo-<slug>`` is a valid ≤63
    volume name."""
    return f"sharedrepo-{repo_slug}"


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


def _exec_socket_paths(name: str, home_uid: int, isolated: bool) -> tuple[str, str]:
    """The ONE derivation of a container's exec socket, as ``(bind path, client path)`` — what the
    daemon is told to bind by the container command the composer authors, and what the client reads
    (off the tool-activation channel for a tool sidecar). Deriving both here is what keeps the two
    sides from drifting; they are the same string for a parity sidecar and differ for a container
    holding a dedicated socket volume, mounted at ``/kubecoderenvtools/var`` there and at an
    ordinary ``/run`` literal in the dev container."""
    if isolated:
        return (
            f"{BUILD_TOOL_SOCKET_DIR}/{BUILD_TOOL_SOCKET_FILE}",
            f"{_build_tool_socket_dev_dir(name)}/{BUILD_TOOL_SOCKET_FILE}",
        )
    path = f"/run/user/{home_uid}/{EXEC_SOCKET_PREFIX}{name}.sock"
    return path, path


def _build_tool_socket_dev_dir(name: str) -> str:
    """Where the DEV container mounts a dedicated socket volume (``/run/kubecoder-exec/<name>``) —
    per-container, so two such containers cannot collide."""
    return f"{BUILD_TOOL_SOCKET_DEV_ROOT}/{name}"


def _exec_daemon_command(binary: str, socket: str) -> list[str]:
    """The container command a socket-serving daemon runs: the binary, bound to its own socket. It
    replaces the keep-alive outright — serving the socket is what holds the container open. Both
    daemons take the socket path as ``argv[1]``: every tool sidecar's ``cexecd``, and the image
    builder's ``kanikod``, which appends the chart's executor flags after it."""
    return [binary, socket]



def _host_path(name: str, path: str) -> dict[str, Any]:
    return {"name": name, "hostPath": {"path": path, "type": "DirectoryOrCreate"}}
