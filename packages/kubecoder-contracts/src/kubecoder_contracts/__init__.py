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
    RenameEnvironmentRequest,
    RepoItem,
    RepoSort,
    ScoredRepoItem,
)
from .environment import (
    Capabilities,
    ClaudeCodeCapability,
    CodeTunnelCapability,
    DeadWeightCopy,
    DeadWeightKind,
    Endpoints,
    Environment,
    EnvIssue,
    EnvStatus,
    ExposedPort,
    GithubCapability,
    GithubLevel,
    IssueSeverity,
    PodInfo,
    Port,
    PortType,
    SambaCapability,
    ServiceStatus,
    Storage,
)
from .events import (
    AgentNotificationData,
    EnvironmentDeletedData,
    EventEnvelope,
    EventType,
)
from .manifest import (
    PLATFORM_ENV_NAMES,
    PLATFORM_ENV_PREFIX,
    ExtraRepo,
    Manifest,
    ManifestCapabilities,
    ManifestCodeTunnel,
    ManifestEnv,
    ManifestPort,
    ManifestTool,
    ManifestToolEnv,
    Preamble,
    ServiceSelector,
    ToolchainSelector,
    is_platform_env_name,
    is_valid_env_var_name,
)
from .mcp import (
    CLEAR_TOOL_NAME,
    NOTIFICATION_TOOL_NAME,
    McpToolDefinition,
    NotificationToolArgs,
    tool_definitions,
)
from .notifications import AgentNotificationForward, NotificationKind
from .problem import Problem, ProblemType
from .project import Autopatch, ProjectComponent, ProjectManifest
from .project_command import (
    ProjectCommandRequest,
    ProjectCommandResult,
    ProjectListResponse,
    ProjectView,
)
from .session import (
    HeadlessCreateRequest,
    HeadlessSendRequest,
    HeadlessStatus,
    LogEvent,
    ResultEvent,
    RuntimeState,
    SessionCwdsResponse,
    SessionEntry,
    SessionListResponse,
    SessionLogResponse,
    SessionMode,
    SessionOpResult,
    SessionRegistryStatus,
    SessionStartRequest,
    SessionState,
    SessionView,
    StatusSnapshot,
)
from .setup_status import SetupStatus, SetupStep, SetupStepStatus
from .sync import (
    RepoSyncOutcome,
    RepoSyncResult,
    RestartDeltaField,
    SyncMode,
    SyncRequest,
    SyncResult,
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
    InstructionSection,
    WorkerClaudeCode,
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
    "RenameEnvironmentRequest",
    "RepoItem",
    "RepoSort",
    "ScoredRepoItem",
    # environment
    "Capabilities",
    "ClaudeCodeCapability",
    "CodeTunnelCapability",
    "DeadWeightCopy",
    "DeadWeightKind",
    "Endpoints",
    "Environment",
    "EnvIssue",
    "EnvStatus",
    "ExposedPort",
    "GithubCapability",
    "GithubLevel",
    "IssueSeverity",
    "PodInfo",
    "Port",
    "PortType",
    "SambaCapability",
    "ServiceStatus",
    "Storage",
    # events
    "AgentNotificationData",
    "EnvironmentDeletedData",
    "EventEnvelope",
    "EventType",
    # manifest
    "PLATFORM_ENV_NAMES",
    "PLATFORM_ENV_PREFIX",
    "ExtraRepo",
    "Manifest",
    "ManifestCapabilities",
    "ManifestCodeTunnel",
    "ManifestEnv",
    "ManifestPort",
    "ManifestTool",
    "ManifestToolEnv",
    "Preamble",
    "ServiceSelector",
    "ToolchainSelector",
    "is_platform_env_name",
    "is_valid_env_var_name",
    # mcp
    "CLEAR_TOOL_NAME",
    "NOTIFICATION_TOOL_NAME",
    "McpToolDefinition",
    "NotificationToolArgs",
    "tool_definitions",
    # notifications
    "AgentNotificationForward",
    "NotificationKind",
    # problem
    "Problem",
    "ProblemType",
    # project
    "Autopatch",
    "ProjectComponent",
    "ProjectManifest",
    # project_command
    "ProjectCommandRequest",
    "ProjectCommandResult",
    "ProjectListResponse",
    "ProjectView",
    # session
    "HeadlessCreateRequest",
    "HeadlessSendRequest",
    "HeadlessStatus",
    "LogEvent",
    "ResultEvent",
    "RuntimeState",
    "SessionCwdsResponse",
    "SessionEntry",
    "SessionListResponse",
    "SessionLogResponse",
    "SessionMode",
    "SessionOpResult",
    "SessionRegistryStatus",
    "SessionStartRequest",
    "SessionState",
    "SessionView",
    "StatusSnapshot",
    # setup_status
    "SetupStatus",
    "SetupStep",
    "SetupStepStatus",
    # sync
    "RepoSyncOutcome",
    "RepoSyncResult",
    "RestartDeltaField",
    "SyncMode",
    "SyncRequest",
    "SyncResult",
    # worker_api
    "ClaudeCodeStatus",
    "ReadyStep",
    "ReadyzReport",
    "StepStatus",
    "TunnelState",
    "TunnelStatus",
    "WorkerStatus",
    # worker_input
    "InstructionSection",
    "WorkerClaudeCode",
    "WorkerCodeTunnel",
    "WorkerEnvConfig",
    "WorkerGithub",
    "WorkerPreamble",
]
