"""Surface ② — controller events (outbound to the bot's callback sink).

At-least-once, unordered, idempotent-by-`id`; each event carries a full `Environment`
snapshot (D025), except `environment.deleted` (only `{envId, name, repo}`) and
`agent.notification` (only `{envId, name, message}`).
See KubeCoderSpecs/api/controller-events.md.
"""

from __future__ import annotations

from datetime import datetime
from enum import StrEnum

from ._base import CamelModel
from .environment import Environment


class EventType(StrEnum):
    provisioning = "environment.provisioning"
    stopping = "environment.stopping"
    starting = "environment.starting"
    deleting = "environment.deleting"
    ready = "environment.ready"
    started = "environment.started"
    stopped = "environment.stopped"
    restarted = "environment.restarted"
    deleted = "environment.deleted"
    error = "environment.error"
    updated = "environment.updated"
    agent_notification = "agent.notification"


class EnvironmentDeletedData(CamelModel):
    env_id: str
    name: str | None = None  # optional display name; null when unset (falls back to env_id)
    repo: str


class AgentNotificationData(CamelModel):
    env_id: str
    name: str | None = None  # optional display name; null when unset (falls back to env_id)
    message: str  # the verbatim agent text (may carry Telegram HTML markup)


class EventEnvelope(CamelModel):
    id: str  # unique; idempotency key for the sink
    type: EventType
    time: datetime
    env_id: str
    data: Environment | EnvironmentDeletedData | AgentNotificationData
