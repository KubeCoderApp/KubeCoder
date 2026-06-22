"""Worker→controller SSE notification forward shape.

The worker hosts an SSE endpoint; the controller subscribes to it (the controller is the
SSE client, preserving D002 — no shape here implies a worker→controller call). Each SSE
event payload is an AgentNotificationForward: a flat tagged envelope with a CLOSED 'kind'
discriminator ('notification' | 'clear') and per-kind optional fields. It is modelled flat
(single struct, optional per-kind fields) rather than as a discriminated union, because it
must project cleanly to generated Go and keep the slice-001 drift gate green. See
KubeCoderSpecs/api/worker-api.md (worker subproject mirrors the endpoint).
"""

from __future__ import annotations

from enum import StrEnum

from ._base import CamelModel


class NotificationKind(StrEnum):
    """Closed discriminator for the SSE notification forward."""

    notification = "notification"
    clear = "clear"
    env_changed = "env-changed"


class AgentNotificationForward(CamelModel):
    """The flat worker→controller SSE notification-forward envelope.

    The worker populates message for a notification kind and sessionName for a clear kind;
    the controller reads kind to branch. sessionName is the slice-003 session name key
    (SessionView.name / SessionOpResult.name). An env-changed forward is a payload-less
    poke: env_id + kind only (message and session_name absent) — it tells the controller to
    reconcile and re-render the env's detail card when the env's worker-status changes (D097).
    """

    env_id: str  # env association (always present)
    kind: NotificationKind  # closed discriminator
    message: str | None = None  # set on a notification forward; verbatim agent text
    session_name: str | None = None  # → sessionName; set on a clear forward; the session name key
