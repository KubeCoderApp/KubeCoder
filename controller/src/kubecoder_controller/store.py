"""The :class:`EnvironmentStore` — reconstructs the full ``Environment`` projection from
the durable + live sources, with no database (D019/D046).

Sources, per env:

- ``metadata.json`` on ZFS → identity (``envId``/``repo``), ``createdAt``, desired ``op``.
- the on-disk ``.kubecoder/config.yaml`` → the env's *shape* (profile, services, ports,
  capabilities, ref) — read fresh every time (D045), so an ad-hoc edit takes effect on the
  next read.
- the live pod/service (from the watch cache) → pod phase/ready/node, the LB IP/DNS.
- the worker status file on ZFS (best-effort) → Claude session state + tunnel state, which
  the controller never fetches from the worker (D002).

``status`` itself is the pure :func:`~kubecoder_controller.status.derive_status` of the op
+ live pod. Building is a pure function of these inputs (:class:`EnvironmentBuilder`); the
store just gathers them.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from pydantic import ValidationError

from kubecoder_contracts import (
    Capabilities,
    ClaudeCodeCapability,
    CodeTunnelCapability,
    Endpoints,
    Environment,
    EnvStatus,
    ExposedPort,
    GithubCapability,
    GithubLevel,
    Manifest,
    PodInfo,
    PodRestart,
    Port,
    PortType,
    ServiceSelector,
    ServiceStatus,
    SetupStatus,
    Storage,
)

from . import naming
from .config import ControllerConfig, Settings, profile_memory_limit
from .live import LiveCache, LivePod, LiveService
from .manifest_reader import (
    ManifestInvalid,
    ManifestNotFound,
    manifest_path,
    read_manifest,
    repo_checkout_dir,
)
from .metadata import EnvMetadata, MetadataStore
from .status import derive_status

logger = logging.getLogger(__name__)

WORKER_STATUS_RELPATH = Path("work/.kubecoder/worker-status.json")
DEFAULT_MEMORY_LIMIT = "8Gi"

# The derived statuses for which a stale prior-run setup blob is suppressed (Concern B, #78):
# a restarting/stopped env must not show a leftover "Setup succeeded" line.
_SETUP_SUPPRESSED_STATUSES = {EnvStatus.stopping, EnvStatus.starting, EnvStatus.stopped}
# The derived statuses for which a live-pod bring-up phrase is surfaced as status_reason
# (Concern C, #78). Gated on the derived PENDING status — NOT pod.ready — so a Failed-phase
# pod (derived `error`) gets no misleading "Starting pod" rider.
_SETUP_PENDING_STATUSES = {EnvStatus.provisioning, EnvStatus.starting}
# Raw k8s `state.waiting.reason` tokens that mean an image pull is in progress / has failed.
_PULLING_REASON = "Pulling"
_PULL_FAILED_REASONS = {"ErrImagePull", "ImagePullBackOff"}
_STARTING_POD_PHRASE = "Starting pod"


@dataclass(frozen=True)
class WorkerStatusSnapshot:
    """The subset of the worker's ZFS status file the projection needs."""

    session_state: str | None = None
    tunnel_state: str | None = None
    tunnel_url: str | None = None
    updated_at: datetime | None = None
    setup: SetupStatus | None = None


def _parse_dt(value: object) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        return datetime.fromisoformat(value)
    except ValueError:
        return None


def _max_dt(*values: datetime | None) -> datetime | None:
    present = [v for v in values if v is not None]
    return max(present) if present else None


def _port_url(
    dns: str | None, port: int, type_: PortType, offload_host: str | None = None
) -> str | None:
    if dns is None:
        return None
    # HTTPS edge offload (D086, slice 026): an offloaded http port's URL is the https edge
    # hostname with NO ``:port`` — a NEW branch that shares only the ``if dns is None`` presence
    # guard above (C2), never the ``:{port}`` formatter below. ``offload_host`` is supplied only
    # by _build_ports for an offloaded port; it defaults None so the _build_services catalog
    # call site (catalog exposed ports are never offloadable) is unaffected.
    if offload_host is not None:
        return f"https://{offload_host}"
    if type_ == PortType.http:
        return f"http://{dns}:{port}"
    if type_ == PortType.https:
        return f"https://{dns}:{port}"
    return None  # tcp / udp / tcp/udp (e.g. raw TCP like postgres) are not URL-addressable


def _normalize_services(manifest: Manifest) -> list[tuple[str, list[int]]]:
    result: list[tuple[str, list[int]]] = []
    for entry in manifest.services:
        if isinstance(entry, ServiceSelector):
            result.append((entry.use, list(entry.expose)))
        else:
            result.append((entry, []))
    return result


def _curated_status_reason(
    meta: EnvMetadata, pod: LivePod | None, status: EnvStatus
) -> str | None:
    """The ``status_reason`` rider (slice 031, Concern C, #78).

    A recorded ``last_error`` detail always wins. Otherwise, only for a still-coming-up env
    (the derived pending statuses ``provisioning``/``starting`` — NOT ``pod.ready``, so a
    Failed-phase pod derived ``error`` gets no rider), the live pod's raw ``waiting`` reason +
    image is curated into a friendly lifecycle phrase. The raw k8s token is never surfaced; a
    pull reason with no image falls back to ``Starting pod`` rather than emit ``Downloading
    None``."""
    if meta.last_error is not None:
        return meta.last_error.detail
    if status not in _SETUP_PENDING_STATUSES or pod is None:
        return None
    reason = pod.waiting_reason
    if pod.waiting_image:
        if reason == _PULLING_REASON:
            return f"Downloading {pod.waiting_image}"
        if reason in _PULL_FAILED_REASONS:
            return f"Image pull failed: {pod.waiting_image}"
    # ContainerCreating / PodInitializing, a pull reason with no image, or a not-ready
    # container with no informative waiting reason → the generic bring-up phrase.
    return _STARTING_POD_PHRASE


class EnvironmentBuilder:
    """Pure assembly of an ``Environment`` from already-gathered inputs."""

    def __init__(self, config: ControllerConfig, settings: Settings) -> None:
        self._config = config
        self._settings = settings

    def build(
        self,
        meta: EnvMetadata,
        manifest: Manifest | None,
        pod: LivePod | None,
        service: LiveService | None,
        worker_status: WorkerStatusSnapshot | None,
    ) -> Environment:
        status = derive_status(meta.op, pod, errored=meta.last_error is not None)
        profile_name = (manifest.profile if manifest else None) or self._config.default_profile
        profile_cfg = self._config.profiles.get(profile_name)
        caps = profile_cfg.capabilities if profile_cfg else []

        svc_dns = service.dns_name if service else None
        dns_name = svc_dns or f"{meta.env_id}.home"
        lb_ip = service.load_balancer_ip if service else None
        ws = worker_status or WorkerStatusSnapshot()

        auto_start = True
        if manifest and manifest.code_tunnel is not None:
            auto_start = manifest.code_tunnel.auto_start
        elif profile_cfg:
            auto_start = profile_cfg.code_tunnel.auto_start

        github_level = manifest.capabilities.github if manifest else GithubLevel.none

        capabilities = Capabilities(
            claude_code=ClaudeCodeCapability(
                enabled="claude-code" in caps,
                session_state=ws.session_state,
            ),
            code_tunnel=CodeTunnelCapability(
                enabled="code-tunnel" in caps,
                auto_start=auto_start,
                state=ws.tunnel_state or "inactive",
                # Surface the https link the controller 307-redirects to the raw vscode:// deep
                # link (D089); the raw ``ws.tunnel_url`` is consumed only as the presence signal.
                # This seam also covers surface-② events (they serialize the full Environment).
                url=self._config.tunnel_open_url(meta.env_id) if ws.tunnel_url else None,
            ),
            github=GithubCapability(level=github_level),
        )

        services = self._build_services(manifest, pod, dns_name)
        ports = self._build_ports(manifest, dns_name, meta.env_id)

        memory_limit = (
            profile_memory_limit(profile_cfg) if profile_cfg else DEFAULT_MEMORY_LIMIT
        )

        pod_info = (
            PodInfo(
                phase=pod.phase,
                ready=pod.ready,
                node_name=pod.node_name,
                started_at=pod.started_at,
                restart_count=pod.restart_count,
                # Present whenever the live pod reports a non-clean reason, regardless of the
                # derived status (additive surfacing, D046 / CT-08).
                restart=(
                    PodRestart(reason=pod.restart_reason, exit_code=pod.restart_exit_code)
                    if pod.restart_reason is not None
                    else None
                ),
            )
            if pod is not None
            else None
        )

        updated_at = (
            _max_dt(meta.created_at, pod.started_at if pod else None, ws.updated_at)
            or meta.created_at
        )

        return Environment(
            env_id=meta.env_id,
            repo=meta.repo,
            ref=manifest.ref if manifest else None,
            profile=profile_name,
            status=status,
            pod=pod_info,
            capabilities=capabilities,
            services=services,
            ports=ports,
            endpoints=Endpoints(dns_name=dns_name, load_balancer_ip=lb_ip),
            memory_limit=memory_limit,
            storage=Storage(env_folder=f"{self._config.storage.zfs_host_path}/{meta.env_id}"),
            created_at=meta.created_at,
            updated_at=updated_at,
            status_reason=_curated_status_reason(meta, pod, status),
            last_error=meta.last_error,
            # Suppress a stale prior-run setup blob while the env is restarting/stopped
            # (Concern B, #78); a running env keeps its setup line.
            setup=None if status in _SETUP_SUPPRESSED_STATUSES else ws.setup,
        )

    def _build_services(
        self, manifest: Manifest | None, pod: LivePod | None, dns_name: str
    ) -> list[ServiceStatus]:
        if manifest is None:
            return []
        state = "ready" if (pod is not None and pod.ready) else "pending"
        result: list[ServiceStatus] = []
        for name, expose in _normalize_services(manifest):
            catalog = self._config.services.get(name)
            port_types = {p.port: p.type for p in catalog.ports} if catalog else {}
            exposed = [
                ExposedPort(
                    port=port,
                    type=port_types.get(port, PortType.tcp),
                    url=_port_url(dns_name, port, port_types.get(port, PortType.tcp)),
                )
                for port in expose
            ]
            result.append(ServiceStatus(name=name, state=state, exposed_ports=exposed))
        return result

    def _build_ports(
        self, manifest: Manifest | None, dns_name: str, env_id: str
    ) -> list[Port]:
        if manifest is None:
            return []
        return [
            Port(
                name=p.name,
                port=p.port,
                type=p.type,
                # An offloaded http port's URL is the https edge host (no :port), derived from the
                # SAME shared helper that builds the front-Service server-name so they cannot
                # drift (slice 026, C2); a non-offloaded port keeps http(s)://dns:port.
                url=_port_url(
                    dns_name,
                    p.port,
                    p.type,
                    offload_host=naming.offload_host(env_id, p.name) if p.ssl_offload else None,
                ),
            )
            for p in manifest.ports
        ]


class EnvironmentStore:
    """Gathers the durable + live sources and projects ``Environment`` objects."""

    def __init__(
        self,
        config: ControllerConfig,
        settings: Settings,
        metadata_store: MetadataStore,
        cache: LiveCache,
    ) -> None:
        self._builder = EnvironmentBuilder(config, settings)
        self._meta = metadata_store
        self._cache = cache

    def _load_manifest(self, env_id: str, meta: EnvMetadata) -> Manifest | None:
        work_root = self._meta.env_dir(env_id) / "work"
        path = manifest_path(repo_checkout_dir(work_root, meta.repo))
        try:
            return read_manifest(path)
        except ManifestNotFound:
            return None
        except ManifestInvalid:
            logger.warning("env %s has an invalid on-disk manifest; projecting degraded", env_id)
            return None

    def _load_worker_status(self, env_id: str) -> WorkerStatusSnapshot | None:
        path = self._meta.env_dir(env_id) / WORKER_STATUS_RELPATH
        if not path.is_file():
            return None
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            return None
        if not isinstance(data, dict):
            return None
        tunnel = data.get("tunnel") if isinstance(data.get("tunnel"), dict) else {}
        return WorkerStatusSnapshot(
            session_state=data.get("sessionState"),
            tunnel_state=tunnel.get("state"),
            tunnel_url=tunnel.get("url"),
            updated_at=_parse_dt(data.get("updatedAt")),
            setup=self._load_setup(env_id, data.get("setup")),
        )

    def _load_setup(self, env_id: str, raw: object) -> SetupStatus | None:
        # Absent / missing is the normal case (stopped env, or before the worker has
        # published) — silently project None. A present-but-malformed blob is genuinely
        # unexpected (the worker always writes a valid SetupStatus), so degrade to None and
        # never raise, but log it so real corruption isn't swallowed invisibly.
        if raw is None:
            return None
        try:
            return SetupStatus.model_validate(raw)
        except ValidationError:
            logger.warning("env %s has an invalid on-disk setup status; projecting None", env_id)
            return None

    def get(self, env_id: str) -> Environment | None:
        meta = self._meta.read(env_id)
        if meta is None:
            return None
        manifest = self._load_manifest(env_id, meta)
        return self._builder.build(
            meta,
            manifest,
            self._cache.get_pod(env_id),
            self._cache.get_service(env_id),
            self._load_worker_status(env_id),
        )

    def list(
        self, status: EnvStatus | None = None, repo: str | None = None
    ) -> list[Environment]:
        envs: list[Environment] = []
        for env_id in self._meta.list_env_ids():
            env = self.get(env_id)
            if env is None:
                continue
            if status is not None and env.status != status:
                continue
            if repo is not None and env.repo != repo:
                continue
            envs.append(env)
        envs.sort(key=lambda e: e.created_at)
        return envs
