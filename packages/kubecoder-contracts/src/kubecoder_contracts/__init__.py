"""KubeCoder shared wire-contract models.

Single source of truth for the three API surfaces (controller REST ①, events ②,
worker REST ③), the repo-owned manifest, and the worker input contract. Imported by
the controller, worker, and bot (decision D037).
"""

from __future__ import annotations

from .controller_api import (
    CapacityEnvironment,
    CapacityView,
    CodeTunnelProfile,
    CreateEnvironmentRequest,
    ListResponse,
    ProfileItem,
    RepoItem,
    RepoSort,
    ScoredRepoItem,
)
from .environment import (
    Capabilities,
    ClaudeCodeCapability,
    CodeTunnelCapability,
    Endpoints,
    Environment,
    EnvStatus,
    ErrorInfo,
    ExposedPort,
    GithubCapability,
    GithubLevel,
    PodInfo,
    PodRestart,
    Port,
    PortType,
    ServiceStatus,
    Storage,
)
from .events import EnvironmentDeletedData, EventEnvelope, EventType
from .manifest import (
    ExtraRepo,
    Manifest,
    ManifestCapabilities,
    ManifestCodeTunnel,
    ManifestPort,
    Preamble,
    ServiceSelector,
)
from .problem import Problem, ProblemType
from .session import (
    RuntimeState,
    SessionEntry,
    SessionListResponse,
    SessionOpResult,
    SessionRegistryStatus,
    SessionState,
    SessionView,
)
from .worker_api import (
    ClaudeCodeStatus,
    ReadyStep,
    ReadyzReport,
    StepStatus,
    TunnelState,
    TunnelStatus,
    WorkerStatus,
)
from .worker_input import (
    WorkerCodeTunnel,
    WorkerEnvConfig,
    WorkerGithub,
    WorkerPreamble,
)

__all__ = [
    # controller_api
    "CapacityEnvironment",
    "CapacityView",
    "CodeTunnelProfile",
    "CreateEnvironmentRequest",
    "ListResponse",
    "ProfileItem",
    "RepoItem",
    "RepoSort",
    "ScoredRepoItem",
    # environment
    "Capabilities",
    "ClaudeCodeCapability",
    "CodeTunnelCapability",
    "Endpoints",
    "Environment",
    "EnvStatus",
    "ErrorInfo",
    "ExposedPort",
    "GithubCapability",
    "GithubLevel",
    "PodInfo",
    "PodRestart",
    "Port",
    "PortType",
    "ServiceStatus",
    "Storage",
    # events
    "EnvironmentDeletedData",
    "EventEnvelope",
    "EventType",
    # manifest
    "ExtraRepo",
    "Manifest",
    "ManifestCapabilities",
    "ManifestCodeTunnel",
    "ManifestPort",
    "Preamble",
    "ServiceSelector",
    # problem
    "Problem",
    "ProblemType",
    # session
    "RuntimeState",
    "SessionEntry",
    "SessionListResponse",
    "SessionOpResult",
    "SessionRegistryStatus",
    "SessionState",
    "SessionView",
    # worker_api
    "ClaudeCodeStatus",
    "ReadyStep",
    "ReadyzReport",
    "StepStatus",
    "TunnelState",
    "TunnelStatus",
    "WorkerStatus",
    # worker_input
    "WorkerCodeTunnel",
    "WorkerEnvConfig",
    "WorkerGithub",
    "WorkerPreamble",
]
