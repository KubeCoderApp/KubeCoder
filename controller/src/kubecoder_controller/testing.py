"""Importable test-support for the controller — fakes, builders, and sample data that stand up a
realistic controller runtime (config, a temp ZFS share with env folders, an in-memory k8s client, a
fake repo fetcher) with no cluster and no network.

This ships in ``src`` (not under ``tests/``) so a **sibling** subproject — notably the bot — can
``import kubecoder_controller.testing`` and drive the real controller FastAPI app in-process over an
httpx ``ASGITransport`` (CN-08). The controller's own ``tests/conftest.py`` re-exports every symbol
here, so ``from .conftest import …`` keeps working unchanged.

``build_controller_app`` is the front door: it returns a :class:`ControllerApp` bundle (the wired
``app`` + its ``context``/``core``/``metadata_store``/``config``/``settings``) built against the
in-memory :class:`FakeCoreV1`, seedable by the caller.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import subprocess
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from functools import partial
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import yaml
from fastapi import FastAPI

from kubecoder_contracts import (
    EditorState,
    EditorStatus,
    EnvActivity,
    HeldCertificate,
    HttpsState,
    HttpsStatus,
    RepoItem,
    RuntimeState,
    SessionEntry,
    SessionMode,
    SessionRegistryStatus,
    SessionState,
    SessionView,
    SetupStatus,
    SshdState,
    SshdStatus,
    TunnelState,
    TunnelStatus,
    WorkerStatus,
)

from . import naming
from .app import create_app
from .auth import ClientRegistry
from .config import ControllerConfig, Settings
from .constants import (
    DEPLOYMENT_ID_ANNOTATION,
    LABEL_ENV_ID,
    LABEL_MANAGED_BY,
    MANAGED_BY,
    OVERFLOW_LEASE_ANNOTATION,
)
from .context import PROJECT_COMMAND_TIMEOUT, ControllerContext
from .dead_weight import DeadWeightDetector
from .k8s import K8sClient
from .live import DISRUPTION_TARGET_CONDITION, LiveCache, WorkerStatusCache
from .metadata import EnvOp, MetadataStore, new_metadata
from .own_address import OwnAddress
from .podcomposer import SecretCatalog, deployment_facility_images
from .repos import RepoService
from .shutdown import ShutdownMark
from .storage import StorageManager
from .store import EnvironmentStore
from .watch import WatchLoop

# The container ``resources`` blocks below cover BOTH branches of the composer's memory-request
# zeroing (D124), so every test composing against this corpus exercises the real shapes: the dev
# container, postgres and the esp-idf toolchain are LIMITS-ONLY (as the real chart is) and come out
# of composition with ``requests.memory: "0"``; minio carries an EXPLICIT request, which the
# composer must never overwrite.
SAMPLE_CONFIG: dict[str, Any] = {
    "defaultProfile": "claude-dev",
    "externalBaseUrl": "https://kubecoder.home",
    "internalBaseUrl": "http://kubecoder-controller.kubecoder-prd.svc.cluster.local:8080",
    "profiles": {
        "claude-dev": {
            "mainContainer": {
                "name": "dev",
                "image": "registry:5000/kube-coder-dev:latest",
                "resources": {"limits": {"memory": "8Gi"}},
            },
            # The profile's own per-env persistent overlay.
            "homeOverlays": [".cache"],
        }
    },
    "services": {
        "postgres": {
            "container": {
                "name": "postgres",
                "image": "registry:5000/postgres:16",
                "resources": {"limits": {"memory": "1Gi"}},
            },
            "dataPath": "/var/lib/postgresql/data",  # persisted on the env subfolder
            "ports": [{"port": 5432, "type": "tcp"}],
        },
        "minio": {
            "container": {
                "name": "minio",
                "image": "registry:5000/minio:latest",
                # The one EXPLICIT request in the corpus — the composer preserves it (D124).
                "resources": {
                    "limits": {"memory": "512Mi"},
                    "requests": {"memory": "256Mi"},
                },
            },
            "ports": [{"port": 9000, "type": "http"}],
        },
    },
    # The operator-curated toolchain catalog (slice 054). Additive — a toolchain is composed only
    # by a test that opts a {use:} entry into the manifest's tools list, so existing tests are
    # unaffected. The raw container carries NO command/args (slice 125 — the composer authors the
    # exec-daemon argv, and a declared one refuses startup) + a mandatory memory limit; homeOverlays
    # + ports exercise the structured siblings.
    "toolchains": {
        "esp-idf": {
            "container": {
                "image": "registry:5000/esp-idf:latest",
                "resources": {"limits": {"memory": "2Gi"}},
            },
            "homeOverlays": [".espressif"],
            "ports": [{"port": 8080, "type": "tcp"}],
        },
    },
    # The deployment's kubeconfig declaration (D085), shaped like the chart's: a base file every
    # env gets and two elevated files behind named grants, both denied by default — so a test's
    # grant matrix and required-key set read like a real deployment's.
    "kubeconfigs": [
        {
            "file": "config",
            "catalogKey": "kubeconfig",
            "description": "read-only on the dev and prd clusters",
        },
        {
            "file": "config-dev-write",
            "catalogKey": "kubeconfig-dev-write",
            "description": "an elevated dev-write kubeconfig",
            "grant": {"name": "kubeDevWrite"},
        },
        {
            "file": "config-prd-write",
            "catalogKey": "kubeconfig-prd-write",
            "description": "an elevated prd-write kubeconfig",
            "grant": {"name": "kubePrdWrite"},
        },
    ],
    "whitelist": [
        {"namespace": "pvginkel", "kind": "user"},
        {"namespace": "netide", "kind": "org"},
    ],
    "placement": {
        "nodeAffinity": [
            {"key": "homelab.local/storage", "value": "zpool5"},
            {"key": "homelab.local/performance", "value": "high"},
        ],
        "tolerations": [
            {
                "key": "homelab.local/performance",
                "operator": "Equal",
                "value": "high",
                "effect": "NoSchedule",
            }
        ],
    },
    # A deployment's exposure vocabulary: its DNS controller reads the hostname annotation off the
    # env Service, its nginx edge the three offload annotations off each front Service.
    "exposure": {
        "dnsSuffix": "home",
        "serviceAnnotations": {"dns.webathome.org/hostname": "{host}"},
        "frontServiceAnnotations": {
            "nginx.webathome.org/server-name": "{host}",
            "nginx.webathome.org/enable-ssl": "yes",
            "nginx.webathome.org/target-port": "{port}",
        },
    },
    "storage": {
        "zfsMountPath": "/zfs",
        "zfsHostPath": "/zpool-dev",
    },
    "github": {"apiBaseUrl": "https://api.github.com"},
    "images": {
        "worker": "registry:5000/kubecoder-worker:latest",
        "vsix": "registry:5000/kubecoder-vsix:latest",
        "localHome": "registry:5000/kube-coder-dev-local-home:latest",
    },
    "nodes": {"srvk8s4": {"maxEnvironments": 2}},
}

# A node carrying the placement labels env pods select on (zpool topology).
PLACEMENT_NODE_LABELS = {"homelab.local/storage": "zpool5", "homelab.local/performance": "high"}

# The deployment id a sample :class:`Settings` carries — shaped like the real one (the chart's UTC
# helm-render stamp, embedded space and all), since the id is opaque and compared verbatim.
SAMPLE_DEPLOYMENT_ID = "2026-07-13 09:41:07Z"

# The catalog Secret's name — the production default of
# ``Settings.catalog_secret_name``.
CATALOG_SECRET_NAME = "kubecoder-secret-catalog"

# The catalog a sample deployment materialises: the three keys ``SAMPLE_CONFIG``'s ``kubeconfigs``
# declare, the ``github-rw`` key a ``github: rw`` manifest needs, plus one operator-declared key a
# manifest can name. This is the LIVE SECRET's key set, and it is the only declaration of the
# admissible names — no config list mirrors it.
SAMPLE_CATALOG_KEYS = (
    "openai-api-key",
    "github-rw",
    "kubeconfig",
    "kubeconfig-dev-write",
    "kubeconfig-prd-write",
)

# The named surface-① clients a sample runtime knows: the two static clients production carries,
# each with its own credential. ``bot``'s is ``test-token``, which is what every driver in this repo
# and in the bot's cross-app suite presents.
SAMPLE_CLIENT_TOKENS = {"bot": "test-token", "mcp": "mcp-test-token"}

SAMPLE_MANIFEST = {
    "profile": "claude-dev",
    "ref": "develop",
    "cwd": "DesignAssistant",
    "capabilities": {"github": "rw"},
    "services": [{"use": "minio", "expose": [9000]}, "postgres"],
    "secrets": {"OPENAI_API_KEY": "openai-api-key"},
    "ports": [{"name": "web", "port": 5000, "type": "http"}],
}


def sample_settings(root: Path) -> Settings:
    """A sample :class:`Settings` rooted under ``root``, carrying the two named surface-① clients in
    :data:`SAMPLE_CLIENT_TOKENS`: a driver authenticates as the ``bot`` client with
    ``Authorization: Bearer test-token``."""
    return Settings(
        config_path=root / "controller.yaml",
        namespace="kubecoder-prd",
        node_name="srvk8s4",
        clients=ClientRegistry(SAMPLE_CLIENT_TOKENS),
        github_token="gh-token",
        catalog_secret_name="kubecoder-secret-catalog",
        deployment_id=SAMPLE_DEPLOYMENT_ID,
    )


def write_env(
    store: MetadataStore,
    env_id: str,
    repo: str,
    *,
    op: EnvOp = EnvOp.create,
    manifest: dict[str, Any] | None = None,
    created_at: datetime | None = None,
    op_set_at: datetime | None = None,
    managed_by: str | None = None,
) -> None:
    """Materialise a full env folder on the share: metadata.json + the on-disk manifest in
    the primary repo checkout.

    Worker-derived detail (session/tunnel/setup) is no longer read off disk (slice 044) — a
    test that needs it seeds the in-memory cache directly via :func:`seed_worker_status`."""
    meta = new_metadata(env_id, repo, op, managed_by=managed_by)
    updates: dict[str, Any] = {}
    if created_at is not None:
        updates["created_at"] = created_at
    if op_set_at is not None:
        updates["op_set_at"] = op_set_at
    if updates:
        meta = meta.model_copy(update=updates)
    store.write(meta)
    if manifest is not None:
        repo_name = repo.split("/")[-1]
        manifest_path = store.env_dir(env_id) / "work" / repo_name / ".kubecoder" / "config.yaml"
        manifest_path.parent.mkdir(parents=True, exist_ok=True)
        manifest_path.write_text(yaml.safe_dump(manifest), encoding="utf-8")


def write_corrupt_env(store: MetadataStore, env_id: str, raw: str = "{ not json") -> None:
    """Materialise an env folder whose ``metadata.json`` does not validate — the poison record
    every reader of the share has to survive (slice 063).

    ``raw`` is written verbatim so a test can pick which half of the fault it drives: bytes that
    still parse as JSON (the reseed salvages the record's identity from them) or bytes that do not
    (it admits an unknown repo)."""
    path = store.metadata_path(env_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(raw, encoding="utf-8")


def seed_pod(
    core: FakeCoreV1,
    env_id: str,
    *,
    phase: str = "Running",
    ready: bool = True,
    deleting: bool = False,
    reason: str | None = None,
    disrupted_by: str | None = None,
    deployment_id: str | None = None,
    overflow_lease: str | None = None,
    container_statuses: list[dict[str, Any]] | None = None,
    init_container_statuses: list[dict[str, Any]] | None = None,
    uid: str | None = None,
) -> dict[str, Any]:
    """Seed ``env_id``'s pod into the fake cluster's pod collection, as the apiserver would hold it:
    env-id labelled, named after the env (``naming.pod_name``), and therefore visible to BOTH the
    watch's list and an imperative ``read_namespaced_pod`` (``K8sClient.get_pod``) — ``FakeCoreV1``
    keeps its two pod stores consistent, so there is no way to seed one and not the other.

    Use it whenever a test needs the pod to be *real* rather than merely cached: the pod-alive
    marker's stamp confirms against the apiserver, so a cache entry alone is (deliberately) not
    enough to stamp. ``deleting=True`` gives it a deletion timestamp (Terminating); ``phase`` /
    ``ready`` drive the liveness classification; ``reason`` sets the **pod-level**
    ``status.reason`` — ``Evicted`` on a node-pressure eviction, which ``live_pod_from_obj`` lifts
    into ``LivePod.restart_reason`` and the failed-pod recorder turns into its message.
    ``disrupted_by`` adds the pod-level ``DisruptionTarget`` condition under that reason — what
    Kubernetes writes when it disrupted the pod deliberately (``EvictionByEvictionAPI`` for the
    Eviction API a drain calls, ``TerminationByKubelet`` for a node-pressure eviction) and what the
    departure detector classifies a *planned* departure on.
    ``deployment_id`` stamps the composer's deployment annotation (slice 083) — that is what makes a
    seeded pod look like one composed by a *previous* deployment (any other value) or by *this* one
    (``SAMPLE_DEPLOYMENT_ID``); omit it for a pre-slice, **unstamped** pod, which the boot roll
    reads as stale. ``overflow_lease`` annotates the timer overflow lease naming that timer (slice
    240). ``container_statuses`` / ``init_container_statuses`` are the status subresource
    lists verbatim (``name`` + ``restart_count`` are what the per-container restart position reads);
    omit them for a pod whose containers have no history worth stating.

    ``uid`` is the apiserver's identity for the pod OBJECT, which every accepted pod carries and a
    same-named replacement never inherits — so it defaults to one derived from the pod name, and
    re-seeding an env's pod is the SAME pod observed again. Pass one explicitly for a pod that
    REPLACED another: that identity is what a durable fact about a pod is matched against
    (``metadata.ReadyWatermark.pod_uid``). Returns the seeded object."""
    obj: dict[str, Any] = {
        "metadata": {
            "name": naming.pod_name(env_id),
            "uid": uid or f"{naming.pod_name(env_id)}-uid",
            "labels": {LABEL_MANAGED_BY: MANAGED_BY, LABEL_ENV_ID: env_id},
        },
        "status": {
            "phase": phase,
            "conditions": [{"type": "Ready", "status": "True" if ready else "False"}],
        },
        "spec": {"node_name": "srvk8s4"},
    }
    if container_statuses is not None:
        obj["status"]["container_statuses"] = container_statuses
    if init_container_statuses is not None:
        obj["status"]["init_container_statuses"] = init_container_statuses
    if deleting:
        obj["metadata"]["deletion_timestamp"] = "2026-07-01T12:00:00Z"
    if reason is not None:
        obj["status"]["reason"] = reason
    if disrupted_by is not None:
        obj["status"]["conditions"].append(
            {"type": DISRUPTION_TARGET_CONDITION, "status": "True", "reason": disrupted_by}
        )
    annotations: dict[str, str] = {}
    if deployment_id is not None:
        annotations[DEPLOYMENT_ID_ANNOTATION] = deployment_id
    if overflow_lease is not None:
        annotations[OVERFLOW_LEASE_ANNOTATION] = overflow_lease
    if annotations:
        obj["metadata"]["annotations"] = annotations
    core.pods = [p for p in core.pods if pod_key(p) != naming.pod_name(env_id)] + [obj]
    return obj


def read_back_pod(body: dict[str, Any]) -> Any:
    """A pod body the composer wrote, as the real ``kubernetes`` client hands it back: a ``V1Pod``
    made by the client's own deserializer, its attributes spelled as production reads them
    (``env_from``, ``secret_key_ref``). ``FakeCoreV1`` serves the body as it was written, so a
    reader of the pod's spec tested over the fake alone is never shown this spelling."""
    from kubernetes.client import ApiClient

    return ApiClient().deserialize(SimpleNamespace(data=json.dumps(body)), "V1Pod")


def seed_worker_status(
    cache: WorkerStatusCache,
    env_id: str,
    *,
    tunnel_state: str = "inactive",
    tunnel_url: str | None = None,
    sshd_state: str = "disabled",
    sshd_opens: str | None = None,
    sshd_certificate_not_after: datetime | None = None,
    editor_state: str = "starting",
    editor_opens: str | None = None,
    editor_port: int | None = None,
    https_state: str = "disabled",
    https_certificate: HeldCertificate | None = None,
    setup: dict[str, Any] | None = None,
    setup_final: bool = False,
    sessions: list[SessionView] | None = None,
    in_use: bool = False,
    last_used_at: datetime | None = None,
) -> WorkerStatus:
    """Seed the in-memory worker-status cache with a hand-built ``WorkerStatus`` for ``env_id``
    (slice 044): the projection reads session/tunnel/setup from cache-entry presence, so this
    is how a test asserts on worker-derived detail. Returns the seeded status.

    ``sessions`` is the env's whole Claude Code session set (slice 189) — what the fleet stream's
    session frame is derived from. It stays off the projection, so it is the ONE field here a test
    reads back through the stream rather than through ``Environment``."""
    status = WorkerStatus(
        env_id=env_id,
        phase="ready",
        code_tunnel=TunnelStatus(state=TunnelState(tunnel_state), url=tunnel_url),
        sshd=SshdStatus(
            state=SshdState(sshd_state),
            opens=sshd_opens,
            certificate_not_after=sshd_certificate_not_after,
        ),
        editor=EditorStatus(state=EditorState(editor_state), opens=editor_opens, port=editor_port),
        https=HttpsStatus(state=HttpsState(https_state), certificate=https_certificate),
        setup=SetupStatus.model_validate(setup) if setup is not None else None,
        setup_final=setup_final,
        sessions=sessions or [],
        activity=EnvActivity(in_use=in_use, last_used_at=last_used_at),
    )
    cache.set(env_id, status)
    return status


def session_view(
    name: str,
    *,
    title: str | None = None,
    mode: SessionMode = SessionMode.interactive,
    state: SessionState = SessionState.running,
    cwd: str = "DA",
    last_activity_at: datetime | None = None,
    working: bool = False,
) -> SessionView:
    """One entry of the session set both session surfaces serve — the shape the fleet stream's
    session frame carries. ``title`` defaults to the name so a test that does not care about the
    label writes one field."""
    return SessionView(
        name=name,
        title=title or name,
        state=state,
        mode=mode,
        cwd=cwd,
        last_activity_at=last_activity_at or datetime(2026, 8, 31, 12, 0, tzinfo=UTC),
        working=working,
    )


def session_entry(
    name: str,
    *,
    title: str | None = None,
    status: SessionRegistryStatus = SessionRegistryStatus.running,
    cwd: str = "DA",
    session_id: str | None = None,
    last_activity_at: datetime | None = None,
) -> SessionEntry:
    """One row of the worker's own ``runtime-state.json`` registry — what a stopped env's session
    list is read from (slice 217). ``title`` is left ABSENT by default, the shape of a row written
    before the field existed and of one whose derivation resolved no label; the reader falls back
    to the name."""
    return SessionEntry(
        name=name,
        session_id=session_id or f"sid-{name}",
        cwd=cwd,
        last_activity_at=last_activity_at or datetime(2026, 8, 31, 12, 0, tzinfo=UTC),
        status=status,
        title=title,
    )


def write_session_registry(store: MetadataStore, env_id: str, rows: list[SessionEntry]) -> Path:
    """Write the worker's registry file for ``env_id`` the way the worker would, and return its
    path. The state dir is the worker's, so a test that wants it must create it — a bring-up does
    that in production (``StorageManager``), and its absence is the fresh-env case."""
    path = store.session_registry_path(env_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        RuntimeState(sessions=rows).model_dump_json(by_alias=True, exclude_none=True),
        encoding="utf-8",
    )
    return path


# The author and committer of every scratch commit :func:`git_checkout` makes.
_GIT_IDENTITY = {
    "GIT_AUTHOR_NAME": "KubeCoder Test",
    "GIT_AUTHOR_EMAIL": "test@kubecoder.invalid",
    "GIT_COMMITTER_NAME": "KubeCoder Test",
    "GIT_COMMITTER_EMAIL": "test@kubecoder.invalid",
}


def git_checkout(repo: Path, *, commit: Sequence[str] = (), stage: Sequence[str] = ()) -> None:
    """A real git repo at ``repo``, made if it is none yet: each ``commit`` path written unless
    already there (a link stays a link), added and committed — no ``commit`` makes no commit — then
    each ``stage`` path written and added. The paths are repo-relative and read literally,
    never as globs. git runs with this process's environment, so a caller that keeps the host's git
    config out of the code under test keeps it out of the layout too; a missing git raises."""
    repo.mkdir(parents=True, exist_ok=True)
    if not os.path.lexists(repo / ".git"):
        _git(repo, "init", "-q")
    for paths, then in ((commit, ("commit", "-q", "-m", "seed")), (stage, ())):
        if not paths:
            continue
        for rel in paths:
            path = repo / rel
            if not os.path.lexists(path):
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text("x\n", encoding="utf-8")
        _git(repo, "--literal-pathspecs", "add", "--", *paths)
        if then:
            _git(repo, *then)


def _git(repo: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-C", str(repo), *args],
        env={**os.environ, **_GIT_IDENTITY},
        stdin=subprocess.DEVNULL,
        capture_output=True,
        check=True,
    )


def _api_exception(
    status: int, *, reason: str = "fake", body: str | bytes | None = None
) -> Exception:
    from kubernetes.client.rest import ApiException

    exc = ApiException(status=status, reason=reason)
    if body is not None:
        exc.body = body
    return exc


def _obj_meta(obj: Any) -> Any:
    return obj.get("metadata") if isinstance(obj, dict) else getattr(obj, "metadata", None)


def _obj_name(obj: Any) -> str | None:
    meta = _obj_meta(obj)
    if meta is None:
        return None
    return meta.get("name") if isinstance(meta, dict) else getattr(meta, "name", None)


def _obj_labels(obj: Any) -> dict[str, str]:
    meta = _obj_meta(obj)
    if meta is None:
        return {}
    labels = meta.get("labels") if isinstance(meta, dict) else getattr(meta, "labels", None)
    return labels or {}


def pod_key(obj: Any) -> str | None:
    """The name a pod is addressable by in :class:`FakeCoreV1` — its ``metadata.name``, or, for a
    fixture pod written without one, its env-id label (the controller's pod name **is** the env-id,
    ``naming.pod_name``). One key for both of the fake's pod views, so a pod that the watch can list
    is a pod an imperative ``get`` can read."""
    name = _obj_name(obj)
    return name if name else _obj_labels(obj).get(LABEL_ENV_ID)


def _labels_match(obj: Any, label_selector: str | None) -> bool:
    """Honour a k8s ``label_selector`` over an object's labels: comma-separated terms, each
    either ``key=value`` (equality) or a bare ``key`` (presence); an object matches iff it
    satisfies ALL terms. An empty/None selector matches everything."""
    if not label_selector:
        return True
    labels = _obj_labels(obj)
    for term in label_selector.split(","):
        term = term.strip()
        if not term:
            continue
        if "=" in term:
            key, _, value = term.partition("=")
            if labels.get(key.strip()) != value.strip():
                return False
        elif term not in labels:
            return False
    return True


class FakeCoreV1:
    """A stand-in for ``CoreV1Api`` — read paths plus the per-env CRUD the lifecycle/tunnel
    flows exercise. Created objects are recorded; reads of an absent object raise a 404
    ``ApiException`` so the K8sClient's create-or-replace / tolerant-delete logic is exercised.
    """

    def __init__(
        self,
        pods: list[Any] | None = None,
        services: list[Any] | None = None,
        node: Any | None = None,
        nodes: list[Any] | None = None,
        *,
        linger_delete_polls: int = 0,
    ) -> None:
        self.pods = pods or []
        self.services = services or []
        self.node = node
        self.nodes = nodes if nodes is not None else [self._default_node()]
        # per-env objects created through the write path, keyed by name
        self.config_maps: dict[str, Any] = {}
        self.secrets: dict[str, Any] = {}
        self.services_named: dict[str, Any] = {}
        self.pods_named: dict[str, Any] = {}
        self.deleted: list[tuple[str, str]] = []  # (kind, name)
        # Per pod-delete, the kwargs delete_namespaced_pod received — so a test can assert at the
        # seam that kill passes a zero-grace deletion option (grace_period_seconds=0) where stop
        # passes none (slice 051, CT-06). Keyed by pod name → the last delete's kwargs.
        self.pod_delete_kwargs: dict[str, dict[str, Any]] = {}
        # Opt-in lingering-delete mode (default 0 = today's instant delete, every existing test
        # untouched). When > 0, delete_namespaced_pod leaves the same-named pod present + marks
        # it Terminating; it survives this many read polls, during which create_namespaced_pod
        # raises the "object is being deleted" 409 — modelling the real grace-period race a
        # restart hits (slice 006 LV-01, #67).
        self._linger_delete_polls = linger_delete_polls
        self._terminating: dict[str, int] = {}  # pod name → remaining read polls before it clears

    @staticmethod
    def _default_node(name: str = "srvk8s4", memory: str = "9Gi") -> Any:
        return SimpleNamespace(
            metadata=SimpleNamespace(name=name, labels=dict(PLACEMENT_NODE_LABELS)),
            status=SimpleNamespace(allocatable={"memory": memory}),
        )

    def list_namespaced_pod(self, _ns: str, **_kw: Any) -> Any:
        # ONE pod collection, two views — exactly as ``list_namespaced_service`` already does for
        # Services. ``self.pods`` is the fixture/watch-seeded list and ``self.pods_named`` holds
        # pods created through the write path; a real apiserver lists and gets the same objects, so
        # the two are unioned here (keyed by ``pod_key``, the created one winning), and
        # ``read_namespaced_pod`` resolves against the same union. That is what stops a
        # ``FakeCoreV1(pods=[…])`` fixture from showing the watch a pod an imperative ``get_pod``
        # cannot find — a divergence the pod-alive marker's confirming read would silently read as
        # "the pod is gone".
        keyless = [obj for obj in self.pods if pod_key(obj) is None]
        return SimpleNamespace(items=[*self._pod_union().values(), *keyless])

    def _pod_union(self) -> dict[str, Any]:
        """Every addressable pod in the fake cluster, keyed by ``pod_key`` (a pod created through
        the write path wins over a same-named fixture pod)."""
        union: dict[str, Any] = {}
        for obj in self.pods:
            key = pod_key(obj)
            if key is not None:
                union[key] = obj
        union.update(self.pods_named)
        return union

    def list_namespaced_service(
        self, _ns: str, label_selector: str | None = None, **_kw: Any
    ) -> Any:
        # The fake holds Services in TWO stores: ``self.services`` (the fixture/watch-seeded list)
        # and ``self.services_named`` (objects created/reconciled through the write path). Every
        # real read here passes a non-empty selector — the watch warm-up + stream pass
        # MANAGED_SELECTOR, list_front_services passes ``front_service_selector`` — so there is no
        # no-selector read-path to special-case. Union both stores, de-dup by object name (the
        # created store wins), then filter by ``label_selector`` so one method serves every caller.
        union: dict[str, Any] = {}
        for obj in self.services:
            union[_obj_name(obj)] = obj
        for name, obj in self.services_named.items():
            union[name] = obj
        items = [obj for obj in union.values() if _labels_match(obj, label_selector)]
        return SimpleNamespace(items=items)

    def list_node(self, **_kw: Any) -> Any:
        return SimpleNamespace(items=self.nodes)

    def read_node(self, _name: str, **_kw: Any) -> Any:
        if self.node is None:
            return SimpleNamespace(status=SimpleNamespace(allocatable={"memory": "64Gi"}))
        return self.node

    # --- per-env CRUD (recording) ------------------------------------------------------

    def create_namespaced_config_map(self, _ns: str, body: Any, **_kw: Any) -> Any:
        self.config_maps[body["metadata"]["name"]] = body
        return body

    def replace_namespaced_config_map(self, name: str, _ns: str, body: Any, **_kw: Any) -> Any:
        self.config_maps[name] = body
        return body

    def read_namespaced_config_map(self, name: str, _ns: str, **_kw: Any) -> Any:
        if name not in self.config_maps:
            raise _api_exception(404)
        return self.config_maps[name]

    def create_namespaced_secret(self, _ns: str, body: Any, **_kw: Any) -> Any:
        # mimic k8s: stringData lands in data, base64-encoded, beside what the body put there
        data = {
            **(body.get("data") or {}),
            **{
                k: base64.b64encode(v.encode()).decode()
                for k, v in (body.get("stringData") or {}).items()
            },
        }
        self.secrets[body["metadata"]["name"]] = SimpleNamespace(data=data)
        return body

    def replace_namespaced_secret(self, name: str, _ns: str, body: Any, **_kw: Any) -> Any:
        return self.create_namespaced_secret(_ns, body)

    def read_namespaced_secret(self, name: str, _ns: str, **_kw: Any) -> Any:
        if name not in self.secrets:
            raise _api_exception(404)
        return self.secrets[name]

    def create_namespaced_service(self, _ns: str, body: Any, **_kw: Any) -> Any:
        self.services_named[body["metadata"]["name"]] = body
        return body

    def replace_namespaced_service(self, name: str, _ns: str, body: Any, **_kw: Any) -> Any:
        # Reconcile-in-place (slice 023, D8): the K8sClient hands back the *read* object with
        # only its spec.ports swapped, so a recorded spec.clusterIP + status.loadBalancer ingress
        # ride through untouched — the fake just records what it was handed.
        self.services_named[name] = body
        return body

    def read_namespaced_service(self, name: str, _ns: str, **_kw: Any) -> Any:
        if name not in self.services_named:
            raise _api_exception(404)
        return self.services_named[name]

    def create_namespaced_pod(self, _ns: str, body: Any, **_kw: Any) -> Any:
        name = body["metadata"]["name"]
        if name in self._terminating:
            raise _api_exception(409, body=f'object is being deleted: pods "{name}" already exists')
        if name in self.pods_named:
            # A same-named, non-terminating pod already exists: k8s rejects the create with a
            # plain AlreadyExists 409 (slice 023, D7). The K8sClient treats this as a success
            # no-op and leaves the existing pod in place (it does NOT overwrite it).
            raise _api_exception(409, body=f'pods "{name}" already exists')
        self.pods_named[name] = body
        return body

    def read_namespaced_pod(self, name: str, _ns: str, **_kw: Any) -> Any:
        if name in self._terminating:
            # Still Terminating: present for now, but each read ticks it toward clearing.
            self._terminating[name] -= 1
            if self._terminating[name] <= 0:
                del self._terminating[name]
                self.pods_named.pop(name, None)
                raise _api_exception(404)
            return self.pods_named[name]
        # Resolved against the SAME union the list path serves (see list_namespaced_pod), so a
        # fixture pod seeded into ``pods`` is readable here too — the fake cannot show the watch a
        # pod that an imperative get then 404s on.
        pod = self._pod_union().get(name)
        if pod is None:
            raise _api_exception(404)
        return pod

    def delete_namespaced_pod(self, name: str, _ns: str, **_kw: Any) -> Any:
        self.deleted.append(("pod", name))
        self.pod_delete_kwargs[name] = _kw
        if self._linger_delete_polls > 0 and name in self.pods_named:
            # Model the grace period: the pod lingers (still present, Terminating) and only
            # clears after this many read polls — until then a recreate hits the 409.
            self._terminating[name] = self._linger_delete_polls
        else:
            # Gone from the cluster, so gone from BOTH views (a deleted fixture pod must not keep
            # showing up in the list — one pod collection, one truth).
            self.pods_named.pop(name, None)
            self.pods = [obj for obj in self.pods if pod_key(obj) != name]

    def delete_namespaced_service(self, name: str, _ns: str, **_kw: Any) -> Any:
        self.deleted.append(("service", name))
        self.services_named.pop(name, None)

    def delete_namespaced_secret(self, name: str, _ns: str, **_kw: Any) -> Any:
        self.deleted.append(("secret", name))
        self.secrets.pop(name, None)

    def delete_namespaced_config_map(self, name: str, _ns: str, **_kw: Any) -> Any:
        self.deleted.append(("config_map", name))
        self.config_maps.pop(name, None)


class VirtualClock:
    """The clock a :class:`K8sClient`'s waits run on in a test: a sleep returns at once and moves
    the clock on by as much, so a wait that reaches its cap costs no real time."""

    def __init__(self) -> None:
        self._now = 0.0

    def now(self) -> float:
        return self._now

    def sleep(self, seconds: float) -> None:
        self._now += seconds


class FakeMetricsV1:
    """A stand-in for ``CustomObjectsApi`` narrowed to the two ``metrics.k8s.io/v1beta1`` reads the
    capacity view takes (slice 086): the named node's ``NodeMetrics`` and the namespace's
    ``PodMetrics``. The second API-group fake beside :class:`FakeCoreV1`.

    Usage is seeded as k8s **quantity strings** — the ``Ki``-suffixed shape metrics-server actually
    returns — so the controller's parsing is exercised rather than bypassed. ``pod_usage`` maps a
    pod name to its **per-container** quantities, because a ``PodMetrics`` object carries no
    pod-level total; a pod left out of it has no sample, as one the metrics API has not scraped yet.
    ``node_usage`` defaults to a sample for the node :meth:`FakeCoreV1._default_node` serves, so the
    two fixtures line up: allocatable on one side, usage on the other.

    ``node_error`` / ``pod_error`` are the **unavailable** metrics API, which is a first-class case
    and not an edge: the RBAC grant ships in the chart and 403s until it is deployed, the APIService
    may be unregistered (404), and this cluster's ``v1beta1.metrics.k8s.io`` flaps (503). Set both
    for the flat-out unavailable API; every such failure must reach the caller as *absent*. They are
    two fields because the capacity view degrades the two tiers **independently**: one tier erroring
    while the other answers is a real state, and an empty ``pod_usage`` cannot express it — that is
    an *available* read with no samples, a materially different answer."""

    def __init__(
        self,
        node_usage: dict[str, str] | None = None,
        pod_usage: dict[str, list[str]] | None = None,
        *,
        node_error: Exception | None = None,
        pod_error: Exception | None = None,
    ) -> None:
        self.node_usage = {"srvk8s4": "2Gi"} if node_usage is None else node_usage
        self.pod_usage = pod_usage or {}
        self.node_error = node_error
        self.pod_error = pod_error
        # Every read, as (method, positional args, kwargs) — so a test can pin BOTH the
        # group/version/plural the client asked for and the request deadline it carried.
        self.calls: list[tuple[str, tuple[Any, ...], dict[str, Any]]] = []

    def get_cluster_custom_object(
        self, group: str, version: str, plural: str, name: str, **kwargs: Any
    ) -> Any:
        self.calls.append(("get_cluster_custom_object", (group, version, plural, name), kwargs))
        if self.node_error is not None:
            raise self.node_error
        if name not in self.node_usage:
            # A node with no seeded sample reads as a not-found, which the caller must absorb as
            # *absent* like every other metrics failure.
            raise _api_exception(404)
        return {
            "metadata": {"name": name},
            "usage": {"cpu": "1500m", "memory": self.node_usage[name]},
        }

    def list_namespaced_custom_object(
        self, group: str, version: str, namespace: str, plural: str, **kwargs: Any
    ) -> Any:
        self.calls.append(
            ("list_namespaced_custom_object", (group, version, namespace, plural), kwargs)
        )
        if self.pod_error is not None:
            raise self.pod_error
        return {
            "items": [
                {
                    "metadata": {"name": name, "namespace": namespace},
                    "containers": [
                        {"name": f"c{index}", "usage": {"cpu": "10m", "memory": quantity}}
                        for index, quantity in enumerate(quantities)
                    ],
                }
                for name, quantities in self.pod_usage.items()
            ]
        }


def seed_secret_catalog(
    core: FakeCoreV1,
    keys: Any = SAMPLE_CATALOG_KEYS,
    *,
    name: str = CATALOG_SECRET_NAME,
) -> None:
    """Seed the catalog Secret into ``core``, in the shape
    ``create_namespaced_secret`` writes (a ``data`` map of base64 values).

    The VALUES are placeholders: composition reads the key set alone, and a test about the secret
    checksums, the one place that reads a value, sets its own."""
    core.secrets[name] = SimpleNamespace(
        data={key: base64.b64encode(b"placeholder").decode() for key in keys}
    )


def fake_secret_catalog(
    keys: Any = SAMPLE_CATALOG_KEYS,
    *,
    name: str = CATALOG_SECRET_NAME,
    namespace: str = "kubecoder-prd",
    core: FakeCoreV1 | None = None,
) -> SecretCatalog:
    """A :class:`~.podcomposer.SecretCatalog` over an in-memory cluster — the composer's live
    admissible-name source, for tests that build a ``PodComposer`` directly.

    ``keys=None`` seeds NO Secret, so the read 404s and the catalog is **unreadable** — the fatal
    branch that must never be confused with an empty one. ``keys=()`` seeds a Secret with no keys,
    which is read-OK-with-no-keys: a different fatal branch (it fails the required-key check)."""
    from kubecoder_controller.podcomposer import SecretCatalog

    core = core if core is not None else FakeCoreV1()
    if keys is not None:
        seed_secret_catalog(core, keys, name=name)
    k8s = K8sClient(namespace, core, FakeMetricsV1(), sleep=lambda _seconds: None)
    return SecretCatalog(k8s, name)


class FakeRepoFetcher:
    def __init__(self, items: list[RepoItem]) -> None:
        self._items = items

    async def fetch_all(self) -> list[RepoItem]:
        return list(self._items)


class InlineExecutor:
    """A ``concurrent.futures.Executor``-shaped stub that runs work synchronously, so a test
    can assert on the result of an async bring-up/teardown deterministically."""

    def submit(self, fn: Any, *args: Any, **kwargs: Any) -> None:
        fn(*args, **kwargs)

    def shutdown(self, wait: bool = True) -> None:  # noqa: FBT001, FBT002 — mirror Executor
        pass


class DeferredExecutor:
    """An ``Executor``-shaped stub that **queues** submitted work instead of running it, and runs
    it only when the test says so (:meth:`run_pending`).

    This is the *production* shape of an async job, and :class:`InlineExecutor` is not: the job slot
    is acquired on the **worker** thread (``env_gate.job``), so between ``executor.submit`` and a
    pool thread picking the work up, ``job_in_flight`` reports **nothing in flight** — for an
    unbounded time (four workers; a cold clone runs for minutes). ``InlineExecutor`` runs the
    bring-up *inside* ``submit``, so by the time a test looks, the slot is either held or already
    released — a suppression it would prove by holding the slot proves nothing about the real
    window (slice 082: no suppression argument for a window outside ``gate.job`` may rest on the
    slot).

    So: submit here, assert ``job_in_flight(env_id) is None``, feed the events that must stay quiet,
    *then* :meth:`run_pending` to let the bring-up actually run."""

    def __init__(self) -> None:
        self.pending: list[tuple[Any, tuple[Any, ...], dict[str, Any]]] = []

    def submit(self, fn: Any, *args: Any, **kwargs: Any) -> None:
        self.pending.append((fn, args, kwargs))

    def run_pending(self) -> None:
        """Run (and drain) every queued job, in submit order. A job that submits further work
        queues it for the next call — never re-entrantly, so a test's control never runs away."""
        queued, self.pending = self.pending, []
        for fn, args, kwargs in queued:
            fn(*args, **kwargs)

    def shutdown(self, wait: bool = True) -> None:  # noqa: FBT001, FBT002 — mirror Executor
        pass


class RecordingGit:
    """A :class:`GitClient`-shaped stub that records clone/checkout requests without touching git.

    ``materialize=True`` makes ``clone_if_absent`` model true clone-if-absent semantics — it
    creates ``dest/.git`` and returns False when the checkout is already present (used by the
    shared-repo dedup / no-op tests, CT-02/CT-04). Default False keeps today's always-clone,
    never-touch-disk behaviour every existing test relies on."""

    def __init__(self, *, materialize: bool = False) -> None:
        self.clones: list[tuple[str, str, str | None]] = []
        self.checkouts: list[tuple[str, str]] = []
        self._materialize = materialize

    def clone_if_absent(self, url: str, dest: Any, ref: str | None = None) -> bool:
        if self._materialize:
            git_dir = Path(str(dest)) / ".git"
            if git_dir.is_dir():
                return False  # present checkout — clone-if-absent no-op (D045)
            git_dir.mkdir(parents=True, exist_ok=True)
        self.clones.append((url, str(dest), ref))
        return True

    def checkout(self, dest: Any, ref: str) -> None:
        self.checkouts.append((str(dest), ref))


def sample_digest(seed: str) -> str:
    """A well-formed ``sha256:`` manifest digest, distinct per ``seed``."""
    return "sha256:" + hashlib.sha256(seed.encode()).hexdigest()


class FakeRegistry:
    """A stand-in for registries' manifest endpoints (D274), served through ``httpx.MockTransport``
    — hand :attr:`http` to ``ImageDigestResolver``. ``HEAD /v2/<repository>/manifests/<tag>``
    answers the digest :attr:`tags` maps ``<host>/<repository>:<tag>`` to, and 404 for any other.
    Setting :attr:`down` makes every request fail to connect; :attr:`requests` records each one."""

    def __init__(self, tags: dict[str, str] | None = None) -> None:
        self.tags = dict(tags or {})
        self.down = False
        self.requests: list[httpx.Request] = []
        self.http = httpx.Client(transport=httpx.MockTransport(self._handle))

    def asked(self) -> list[str]:
        """Each request as the ``<host>/<repository>:<tag>`` reference it asked for."""
        return [_asked_reference(request) for request in self.requests]

    def _handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if self.down:
            raise httpx.ConnectError("registry unreachable", request=request)
        digest = self.tags.get(_asked_reference(request))
        if request.method != "HEAD" or digest is None:
            return httpx.Response(404)
        return httpx.Response(200, headers={"Docker-Content-Digest": digest})


def _asked_reference(request: httpx.Request) -> str:
    match = re.fullmatch(r"/v2/(.+)/manifests/([^/]+)", request.url.path)
    assert match is not None, request.url
    return f"{request.url.netloc.decode()}/{match[1]}:{match[2]}"


class RecordingReclaimClient:
    """A ``ReclaimSidecarClient``-shaped stub: records every unregister payload and answers with a
    configurable verdict (default confirmed) — no sidecar, no network (slice 105). The reclaim
    sidecar is an external HTTP actuator, so this fake fronts a component we don't control, like
    ``FakeRepoFetcher``/``RecordingGit``."""

    def __init__(self, *, ok: bool = True) -> None:
        self.calls: list[bytes] = []
        self.ok = ok

    def unregister(self, code_tunnel: bytes) -> bool:
        self.calls.append(code_tunnel)
        return self.ok

    def close(self) -> None:
        return


def storage_aligned_config(config: ControllerConfig, root: Path) -> ControllerConfig:
    """A copy of ``config`` whose ZFS mount path points at ``root`` (a temp dir), so the
    StorageManager + MetadataStore write to the same place during tests."""
    storage = config.storage.model_copy(update={"zfs_mount_path": str(root)})
    return config.model_copy(update={"storage": storage})


def make_store(
    config: ControllerConfig,
    settings: Settings,
    metadata_store: MetadataStore,
    cache: LiveCache,
    worker_status_cache: WorkerStatusCache,
    own_address: OwnAddress | None = None,
) -> EnvironmentStore:
    """Build an :class:`EnvironmentStore` + its :class:`DeadWeightDetector`, both wired at the
    metadata store's root (slice 058). The config is storage-aligned so the detector's
    ``StorageManager`` stats the same tree the store projects, matching :func:`make_context`.
    Without an ``own_address``, KubeCoder's links to itself go by ``externalBaseUrl`` alone."""
    aligned = storage_aligned_config(config, metadata_store.root)
    detector = DeadWeightDetector(
        metadata_store, StorageManager(aligned), aligned.github.clone_host
    )
    return EnvironmentStore(
        aligned,
        settings,
        metadata_store,
        cache,
        worker_status_cache,
        detector,
        own_address or OwnAddress(aligned),
    )


def make_context(
    config: ControllerConfig,
    settings: Settings,
    metadata_store: MetadataStore,
    *,
    core_v1: FakeCoreV1 | None = None,
    metrics_v1: FakeMetricsV1 | None = None,
    repo_items: list[RepoItem] | None = None,
    git: Any | None = None,
    watch_factory: Any | None = None,
    clock: Any | None = None,
    exit_fn: Any | None = None,
    notifications_stream: Any | None = None,
    stuck_env_clock: Any | None = None,
    executor: Any | None = None,
    fleet_hub: Any | None = None,
    reclaim_client: Any | None = None,
    registry: FakeRegistry | None = None,
    enrollments: Any | None = None,
    timer_clock: Any | None = None,
    webhook_transport: httpx.AsyncBaseTransport | None = None,
    usage_transport: httpx.AsyncBaseTransport | None = None,
    usage_clock: Any | None = None,
    worker_transport: httpx.AsyncBaseTransport | None = None,
    booting: bool = False,
) -> ControllerContext:
    """A wired controller context over the fakes. ``booting=True`` composes it as the process has
    it DURING boot — the departure detector's boot window still open (slice 190); the default
    composes a booted one, which is the state every steady-state test drives. ``worker_transport``
    carries the shared worker client's calls — the tunnel, session and editor-token proxies' — to a
    test's ``httpx.MockTransport``."""
    from kubecoder_controller.capacity import CapacityService
    from kubecoder_controller.certificate_authority import build_certificate_authority
    from kubecoder_controller.change_reconciler import ChangeReconciler
    from kubecoder_controller.client_credentials import ClientCredentialStore
    from kubecoder_controller.client_enrollment import PendingEnrollments
    from kubecoder_controller.dead_weight import DeadWeightDetector
    from kubecoder_controller.departure import DepartureDetector
    from kubecoder_controller.editor import EditorService
    from kubecoder_controller.env_state_stream import EnvStateHub
    from kubecoder_controller.env_wait import EnvWaitService
    from kubecoder_controller.environment_service import EnvironmentService
    from kubecoder_controller.file_service import FileService
    from kubecoder_controller.fleet_stream import FleetStreamHub
    from kubecoder_controller.https_certificates import (
        HttpsCertificateLoop,
        HttpsCertificateService,
    )
    from kubecoder_controller.image_digests import ImageDigestResolver
    from kubecoder_controller.launch_cwds import LaunchCwdService
    from kubecoder_controller.notification_cursors import NotificationCursorStore
    from kubecoder_controller.notifications import NotificationSubscriptionManager
    from kubecoder_controller.pod_alive import PodAliveObserver
    from kubecoder_controller.podcomposer import PodComposer, SecretCatalog
    from kubecoder_controller.projects import ProjectService
    from kubecoder_controller.prompt_run import PromptRunner
    from kubecoder_controller.ready_watermark import ReadyWatermarkObserver
    from kubecoder_controller.rename_service import RenameService
    from kubecoder_controller.repo_cleanup_service import RepoCleanupService
    from kubecoder_controller.sessions import SessionService, open_response_stream
    from kubecoder_controller.ssh_identity import (
        SshHostIdentityLoop,
        SshHostIdentityService,
    )
    from kubecoder_controller.standalone_run_store import StandaloneRunStore
    from kubecoder_controller.standalone_runs import StandaloneRunService
    from kubecoder_controller.storage import StorageManager
    from kubecoder_controller.stuck_env import StuckEnvLoop, StuckEnvService
    from kubecoder_controller.timer_scheduler import TimerLoop, TimerScheduler
    from kubecoder_controller.timer_store import TimerStore
    from kubecoder_controller.timers import TimerService
    from kubecoder_controller.tunnel import TunnelService
    from kubecoder_controller.tunnel_reservations import (
        TunnelReservationLoop,
        TunnelReservationService,
    )
    from kubecoder_controller.upgrade_roll import UpgradeRollService
    from kubecoder_controller.usage import CREDENTIALS_PATH, UsagePoller
    from kubecoder_controller.webhooks import WebhookSender
    from kubecoder_controller.worker_client import WorkerClient

    config = storage_aligned_config(config, metadata_store.root)
    core = core_v1 or FakeCoreV1()
    metrics = metrics_v1 or FakeMetricsV1()
    # The create_pod retry's inter-poll sleep is a no-op in tests (the get_pod polls themselves
    # tick the fake's lingering-delete counter down), so the retry loop runs instantly.
    k8s_clock = VirtualClock()
    k8s = K8sClient(settings.namespace, core, metrics, clock=k8s_clock.now, sleep=k8s_clock.sleep)
    # A deployment whose catalog Secret is there — the normal state. A test that wants the
    # unreadable-catalog branch pops it back off ``core.secrets``. Seeded only when the caller has
    # not already provided one, so a test can seed a narrower key set through ``core_v1``.
    if settings.catalog_secret_name not in core.secrets:
        seed_secret_catalog(core, name=settings.catalog_secret_name)
    cache = LiveCache()
    own_address = OwnAddress(config, settings.external_service)
    worker_status_cache = WorkerStatusCache()
    # 187 — the minted-credential store on the share, wired exactly as the production root
    # (context.py): a test that mints or revokes drives the real store over its tmp share.
    client_credentials = ClientCredentialStore(metadata_store.root, settings.clients.names)
    # 187 — the real pending set unless a test needs a narrower one (a fake clock to age a request
    # past its TTL, a capacity of one to reach the cap).
    pending_enrollments = enrollments or PendingEnrollments()
    storage = StorageManager(config)
    detector = DeadWeightDetector(metadata_store, storage, config.github.clone_host)
    store = EnvironmentStore(
        config, settings, metadata_store, cache, worker_status_cache, detector, own_address
    )
    repo_service = RepoService(FakeRepoFetcher(repo_items or []), metadata_store)
    capacity = CapacityService(config, settings, store, k8s)

    # 164 — the pushed-state hub, wired exactly as the production root (context.py).
    env_state_hub = EnvStateHub(store.get)
    # 182 — the fleet-wide client stream. A test that asserts on what reached subscribers passes a
    # recording subclass instead (``fleet_hub=``), and gets exactly what the wired reconciler
    # publishes through the composed hook.
    fleet_stream_hub = fleet_hub or FleetStreamHub(NotificationCursorStore(metadata_store.root))
    # 187 — IDENTICAL to the production root (context.py), and assigned on the injected recording
    # hub too, so a test that records the stream sees the same connect seed a real client gets.
    fleet_stream_hub.pending_enrollments = pending_enrollments.pending
    # 227 — the timers on the tmp share, wired as the production root (context.py), fleet hub
    # included; ``timer_clock`` pins the moment a create stamps.
    timer_kwargs: dict[str, Any] = {} if timer_clock is None else {"clock": timer_clock}
    timers = TimerService(
        TimerStore(metadata_store.root),
        metadata_store,
        fleet_stream_hub,
        timezone=config.timezone,
        **timer_kwargs,
    )
    reconciler = ChangeReconciler(store, env_state_hub, fleet_stream_hub)
    # 063 — the poison-record repair's own publish, IDENTICAL to the production root (context.py).
    metadata_store.on_quarantine = reconciler.publish_repaired
    # Forward the optional test seams to WatchLoop; None falls through to its production
    # defaults (kubernetes.watch.Watch / time.monotonic / os._exit).
    watch_kwargs: dict[str, Any] = {}
    if watch_factory is not None:
        watch_kwargs["watch_factory"] = watch_factory
    if clock is not None:
        watch_kwargs["clock"] = clock
    if exit_fn is not None:
        watch_kwargs["exit_fn"] = exit_fn
    # Synchronous by default (a bring-up completes inside ``submit``, so a test can assert on its
    # result); ``executor=DeferredExecutor()`` models the real queued-but-not-yet-running job.
    executor = executor or InlineExecutor()
    composer = PodComposer(
        config,
        settings.namespace,
        SecretCatalog(k8s, settings.catalog_secret_name),
        settings.deployment_id,
        settings.fleet_adapter,
        settings.node_name,
        own_address,
    )
    git_client = git or RecordingGit()
    # 105 — tunnel reservation reclaim over a RECORDING sidecar stub (no network), wired exactly as
    # the production root wires the real client.
    tunnel_reservations = TunnelReservationService(
        metadata_store,
        storage,
        reclaim_client or RecordingReclaimClient(),
        tunnel_enabled=config.code_tunnel.enabled,
        max_tunnels=config.max_tunnels,
    )
    tunnel_reservation_loop = TunnelReservationLoop(tunnel_reservations)
    # 231 — the registry lookups over a FakeRegistry (no network), wired as the production root.
    image_digests = ImageDigestResolver(
        config.digest_registries,
        deployment_facility_images(config),
        k8s,
        (registry or FakeRegistry()).http,
    )
    env_service = EnvironmentService(
        config=config,
        settings=settings,
        k8s=k8s,
        metadata_store=metadata_store,
        storage=storage,
        composer=composer,
        git=git_client,
        capacity=capacity,
        store=store,
        reconciler=reconciler,
        executor=executor,
        reservations=tunnel_reservations,
        image_digests=image_digests,
    )
    # 216 — ①'s held lifecycle calls, wired exactly as the production root (context.py).
    env_waiter = EnvWaitService(env_state_hub, env_service.job_pending, store.get)
    worker_client = WorkerClient(httpx.AsyncClient(transport=worker_transport))
    tunnel_service = TunnelService(store, cache, k8s, worker_client)
    editor_service = EditorService(store, cache, k8s, worker_client)
    session_service = SessionService(
        store, cache, k8s, worker_client, open_response_stream(httpx.AsyncClient())
    )
    launch_cwd_service = LaunchCwdService(config, store, cache, k8s, storage)
    # 076 — the project proxy rides a DEDICATED long-read-timeout worker client (a build/test/setup
    # blocks for minutes, past the shared 15 s client), mirroring the production composition root.
    project_worker_http_client = httpx.AsyncClient(timeout=PROJECT_COMMAND_TIMEOUT)
    project_service = ProjectService(
        store,
        cache,
        k8s,
        WorkerClient(project_worker_http_client),
        storage,
        config.github.clone_host,
    )
    rename_service = RenameService(
        metadata_store, store, cache, k8s, worker_client, reconcile=reconciler.reconcile
    )

    # 227 / 237 — the prompt runner, the timer scheduler and the standalone runs, wired as the
    # production root (context.py) on the same clock as the timers: a test drives a pass through
    # ``timer_scheduler.tick_once()``.
    prompt_runner = PromptRunner(
        store,
        metadata_store,
        env_service,
        env_waiter,
        session_service,
        timers.record_forced_stop,
        timers.exists,
        run_timeout=timedelta(minutes=config.timers.run_timeout_minutes),
        queue=timedelta(minutes=config.timers.queue_minutes),
        **timer_kwargs,
    )
    timer_scheduler = TimerScheduler(timers, prompt_runner, **timer_kwargs)
    webhook_http_client = httpx.AsyncClient(transport=webhook_transport)
    standalone_runs = StandaloneRunService(
        StandaloneRunStore(metadata_store.root),
        prompt_runner,
        WebhookSender(webhook_http_client),
        **timer_kwargs,
    )
    timer_loop = TimerLoop(
        timer_scheduler,
        partial(prompt_runner.recover, timer_scheduler.recover, standalone_runs.recover),
    )

    # 170 — the SSH host-identity service + its renewal loop, wired exactly as the production
    # root (context.py) but with NO step-ca client: a driven app must never shell out to `step`.
    # The signing tests build the service directly over an injected runner (test_ssh_identity).
    ssh_identity = SshHostIdentityService(
        config,
        metadata_store,
        storage,
        cache,
        worker_status_cache,
        k8s,
        worker_client,
        ca=None,
    )
    ssh_identity_loop = SshHostIdentityLoop(ssh_identity)

    # The environments' HTTPS certificates, wired as the production root (context.py).
    certificate_authority = build_certificate_authority(config)
    https_certificates = HttpsCertificateService(
        config,
        cache,
        worker_status_cache,
        k8s,
        worker_client,
        authority=certificate_authority,
    )
    https_certificate_loop = HttpsCertificateLoop(https_certificates)

    notifications = NotificationSubscriptionManager(
        store,
        metadata_store,
        cache,
        worker_status_cache,
        k8s,
        httpx.AsyncClient(),
        worker_client,
        emit=reconciler.publish_agent_notification,
        reconcile=reconciler.reconcile,
        push_ssh_identity=ssh_identity.ensure_pushed,
        push_https_certificate=https_certificates.ensure_pushed,
        open_stream=notifications_stream,
    )

    # 082 + 184 — the pod-alive marker and the last-Ready restart watermark + the
    # uncommanded-departure detector + the composed hook, IDENTICAL to the production root
    # (context.py): the observations and the detection run ahead of the reconciler, and all three
    # confirm against the (fake) apiserver.
    pod_alive = PodAliveObserver(metadata_store, cache, k8s)
    ready_watermark = ReadyWatermarkObserver(metadata_store, cache, k8s)
    departure = DepartureDetector(metadata_store, cache, k8s, env_service)
    if not booting:
        # The lifespan's own close of the boot window (app.py, right after the boot stuck-env
        # pass), inlined: a test that drives the composed hook directly has no lifespan to close
        # it, and a detector left disarmed would answer every departure test with silence.
        departure.close_boot_window()

    def on_change(env_id: str) -> None:
        pod_alive.observe(env_id)
        ready_watermark.observe(env_id)
        departure.check(env_id)
        reconciler.reconcile(env_id)
        notifications.on_env_changed(env_id)

    # 063 — the reconnect replay's union source, IDENTICAL to the production root (context.py).
    watch = WatchLoop(
        k8s,
        cache,
        on_change=on_change,
        on_synced=reconciler.baseline,
        known_env_ids=metadata_store.list_env_ids,
        own_address=own_address,
        **watch_kwargs,
    )

    # 023 — the stuck-env backstop. ``stuck_env_clock`` is an optional DATETIME-returning
    # fake for the grace seam (the grace compare is ``clock() - op_set_at`` where op_set_at is a
    # datetime, so a float clock — like WatchLoop's monotonic ``clock`` seam — would TypeError);
    # None falls through to the production ``datetime.now(UTC)`` default.
    stuck_env_kwargs: dict[str, Any] = {}
    if stuck_env_clock is not None:
        stuck_env_kwargs["clock"] = stuck_env_clock
    shutdown = ShutdownMark()
    stuck_env = StuckEnvService(
        metadata_store,
        cache,
        reconciler,
        storage=storage,
        env_service=env_service,
        pod_alive=pod_alive,
        ready_watermark=ready_watermark,
        shutdown=shutdown,
        **stuck_env_kwargs,
    )
    stuck_env_loop = StuckEnvLoop(stuck_env)

    # 083 — the boot upgrade roll (D156), IDENTICAL to the production root (context.py): it reads
    # the controller's own deployment id off the settings and drives the normal stop→start ops.
    upgrade_roll = UpgradeRollService(
        metadata_store,
        cache,
        reconciler,
        env_service,
        k8s,
        deployment_id=settings.deployment_id,
    )

    # 058 — the dead-weight cleanup action (EP-01).
    repo_cleanup_service = RepoCleanupService(
        metadata_store=metadata_store,
        store=store,
        storage=storage,
        detector=detector,
        reconcile=reconciler.reconcile,
    )

    # 251 — the usage poll, wired as the production root (context.py) over the shared home of the
    # temp share. Omitted, its transport refuses every call, so no test reaches the endpoint.
    usage_http_client = httpx.AsyncClient(
        transport=usage_transport or httpx.MockTransport(_no_usage_endpoint)
    )
    usage = UsagePoller(
        Path(config.storage.home_mount_path) / CREDENTIALS_PATH,
        usage_http_client,
        publish=fleet_stream_hub.publish_usage,
        **({} if usage_clock is None else {"clock": usage_clock}),
    )
    fleet_stream_hub.current_usage = lambda: usage.reading

    return ControllerContext(
        settings=settings,
        config=config,
        k8s=k8s,
        metadata_store=metadata_store,
        client_credentials=client_credentials,
        enrollments=pending_enrollments,
        cache=cache,
        own_address=own_address,
        worker_status_cache=worker_status_cache,
        store=store,
        env_state_hub=env_state_hub,
        env_waiter=env_waiter,
        fleet_stream_hub=fleet_stream_hub,
        repo_service=repo_service,
        capacity=capacity,
        watch=watch,
        pod_alive=pod_alive,
        ready_watermark=ready_watermark,
        departure=departure,
        shutdown=shutdown,
        stuck_env=stuck_env,
        stuck_env_loop=stuck_env_loop,
        upgrade_roll=upgrade_roll,
        repo_cleanup_service=repo_cleanup_service,
        file_service=FileService(config, metadata_store, store, storage, env_service.hold_tree),
        tunnel_reservations=tunnel_reservations,
        tunnel_reservation_loop=tunnel_reservation_loop,
        ssh_identity=ssh_identity,
        ssh_identity_loop=ssh_identity_loop,
        certificate_authority=certificate_authority,
        https_certificates=https_certificates,
        https_certificate_loop=https_certificate_loop,
        timers=timers,
        prompt_runner=prompt_runner,
        timer_scheduler=timer_scheduler,
        standalone_runs=standalone_runs,
        timer_loop=timer_loop,
        usage=usage,
        env_service=env_service,
        image_digests=image_digests,
        tunnel_service=tunnel_service,
        editor_service=editor_service,
        session_service=session_service,
        launch_cwd_service=launch_cwd_service,
        project_service=project_service,
        project_worker_http_client=project_worker_http_client,
        rename_service=rename_service,
        executor=executor,
        http_client=None,
        notifications=notifications,
        webhook_http_client=webhook_http_client,
        usage_http_client=usage_http_client,
    )


def _no_usage_endpoint(request: httpx.Request) -> httpx.Response:
    raise httpx.ConnectError("a composed test context has no usage endpoint", request=request)


@dataclass
class ControllerApp:
    """The wired controller app bundle a driver seeds + drives: the FastAPI ``app``, its
    ``context``, the in-memory ``core`` (seed pods/services/secrets on it), the ``metadata_store``
    (seed envs on it via :func:`write_env`), and the ``config``/``settings`` the app runs with."""

    app: FastAPI
    context: ControllerContext
    core: FakeCoreV1
    metadata_store: MetadataStore
    config: ControllerConfig
    settings: Settings


def build_controller_app(
    *,
    metadata_store: MetadataStore | None = None,
    root: Path | None = None,
    config: ControllerConfig | None = None,
    settings: Settings | None = None,
    core_v1: FakeCoreV1 | None = None,
    **context_kwargs: Any,
) -> ControllerApp:
    """Build the real controller FastAPI app against the in-memory :class:`FakeCoreV1`, returned as
    a :class:`ControllerApp` bundle the caller can seed (``.metadata_store`` via :func:`write_env`,
    ``.core`` for k8s objects) and drive in-process (``.app`` over an httpx ``ASGITransport``).

    Exactly one of ``metadata_store`` / ``root`` selects the mode; passing both or neither raises
    ``ValueError``:

    - **Mode A** (``metadata_store=``): the caller supplies its own store (and usually its own
      ``config``/``settings``) — the existing ``_client_ctx`` path.
    - **Mode B** (``root=``): the helper synthesizes a ``MetadataStore(root / "zfs")`` plus a sample
      config + settings, so a caller (e.g. the bot) needs only a ``tmp_path``.

    ``config``/``settings``/``core_v1`` are independent optional overrides in either mode;
    ``context_kwargs`` forward to :func:`make_context` (``repo_items``, ``git``, …)."""
    if (metadata_store is None) == (root is None):
        raise ValueError("build_controller_app requires exactly one of metadata_store= or root=")
    if metadata_store is None:
        assert root is not None
        metadata_store = MetadataStore(root / "zfs")
    if config is None:
        config = ControllerConfig.model_validate(SAMPLE_CONFIG)
    if settings is None:
        settings = sample_settings(metadata_store.root)
    core = core_v1 or FakeCoreV1()
    context = make_context(config, settings, metadata_store, core_v1=core, **context_kwargs)
    app = create_app(context)
    return ControllerApp(
        app=app,
        context=context,
        core=core,
        metadata_store=metadata_store,
        config=context.config,
        settings=settings,
    )


def now() -> datetime:
    return datetime.now(UTC)
