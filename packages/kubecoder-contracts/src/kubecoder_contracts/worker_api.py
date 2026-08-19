"""Surface ③ — the worker REST API responses (served by the worker, parsed by the
controller). See KubeCoderSpecs/api/worker-api.md.
"""

from __future__ import annotations

from datetime import datetime
from enum import StrEnum

from pydantic import Field

from ._base import CamelModel
from .session import SessionState
from .setup_status import SetupStatus


class TunnelState(StrEnum):
    inactive = "inactive"
    starting = "starting"
    login_required = "login_required"
    active = "active"


class TunnelStatus(CamelModel):
    state: TunnelState
    # an https link that 307-redirects (through the controller) to the vscode://
    # deep link, so it is tappable in clients like Telegram; the worker emits the
    # raw vscode:// value, which the controller rewrites to this https form before
    # surfacing it (D089)
    url: str | None = None
    # present only on the first-ever device login across all envs (D042)
    verification_uri: str | None = None
    user_code: str | None = None
    expires_at: datetime | None = None


class StepStatus(StrEnum):
    pending = "pending"
    in_progress = "in-progress"
    done = "done"
    skipped = "skipped"
    failed = "failed"


class ReadyStep(CamelModel):
    name: str
    status: StepStatus
    error: str | None = None  # populated when status == failed


class ReadyzReport(CamelModel):
    """`/readyz` — the load-bearing env-ready signal (worker setup only, no services)."""

    ready: bool
    phase: str
    steps: list[ReadyStep] = Field(default_factory=list)


class ClaudeCodeStatus(CamelModel):
    enabled: bool
    session_state: SessionState  # running | stopped
    tmux_session: str | None = None
    session_id: str | None = None  # captured via the SessionStart hook (D041)
    resumed_from: str | None = None  # null on a fresh session
    last_activity_at: datetime | None = None


class WorkerStatus(CamelModel):
    env_id: str
    phase: str
    claude_code: ClaudeCodeStatus
    code_tunnel: TunnelStatus
    setup: SetupStatus | None = None  # advisory setup status; absent until the worker writes it
    # whether `setup` is the advisory sequence's LAST status. The controller cannot derive this
    # from `setup.overall`, which reads `succeeded` in every gap between one step's outcome and
    # the next step being appended.
    setup_final: bool
