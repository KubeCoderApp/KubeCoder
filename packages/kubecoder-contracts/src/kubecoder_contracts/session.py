"""Session shapes — the per-env runtime-state registry plus the live session
list/op types served on surface ③ (worker) and proxied on surface ① (controller).
See KubeCoderSpecs/api/worker-api.md and KubeCoderSpecs/api/controller-api.md.

KubeCoder tracks **many** Claude sessions per env, all restored on the next boot.
The persisted ``runtime-state.json`` registry (``RuntimeState`` / ``SessionEntry``)
carries the restore-disambiguating ``status`` ({running, was-running}); the live wire
view (``SessionView``) reports the derived liveness ``state`` ({running, stopped}) — the
two are deliberately disjoint closed sets (D2): ``was-running`` is the SIGTERM teardown
marker and must never surface on a live list. The shared ``SessionView`` is reused by both
the surface-③ list and the localhost list/connect-info; its optional ``summary`` is the
localhost-only ``/resume``-style hint the controller never sees (D3). The ops are
path-parameterized and response-only — no request-body types (D4).
"""

from __future__ import annotations

from datetime import datetime
from enum import StrEnum

from pydantic import Field

from ._base import CamelModel


class SessionRegistryStatus(StrEnum):
    """Persisted registry status — the restore disambiguator (D2)."""

    running = "running"
    was_running = "was-running"


class SessionState(StrEnum):
    """Live session liveness derived by the worker from registry ⨝ live tmux (D2)."""

    running = "running"
    stopped = "stopped"


class SessionEntry(CamelModel):
    """One persisted registry row (the worker owns the file path + IO)."""

    name: str  # stable key: claude, claude-2, …
    session_id: str
    cwd: str
    last_activity_at: datetime
    status: SessionRegistryStatus


class RuntimeState(CamelModel):
    """The whole ``runtime-state.json`` file shape (D-C)."""

    sessions: list[SessionEntry] = Field(default_factory=list)


class SessionView(CamelModel):
    """The live wire view shared by the surface-③ list + the localhost list (D3)."""

    name: str
    state: SessionState
    cwd: str
    last_activity_at: datetime
    summary: str | None = None  # localhost-only /resume-style hint; absent by default


class SessionListResponse(CamelModel):
    """Concrete (non-generic) list envelope — generics do not project to Go."""

    sessions: list[SessionView] = Field(default_factory=list)


class SessionOpResult(CamelModel):
    """The result of ``start`` / ``clear`` — the affected session's identity (D4)."""

    name: str
    state: SessionState
    session_id: str
