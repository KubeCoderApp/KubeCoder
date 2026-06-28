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
localhost-only ``/resume``-style hint the controller never sees (D3). The ops are mostly
path-parameterized and response-only, but the **create** op now carries an optional
``cwd`` request input (``SessionStartRequest``) — the launch-cwd-picker widening of the
original response-only stance (D104 amends D4); the other ops stay path-parameterized.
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


class SessionStartRequest(CamelModel):
    """The optional create-op input — the operator's chosen launch cwd (D104 amends D4).

    ``cwd`` is a ``/work``-relative or absolute path the worker resolves through its single
    rule (D091) and records as the session's cwd (D081). Absent ⇒ today's cwd-less behaviour
    (launch in the env's configured cwd). ``cwd`` ONLY — the worker-local localhost create
    body's ``suppressEmit`` is localhost-only and is rejected here by ``extra="forbid"``.
    """

    cwd: str | None = None


class SessionCwdsResponse(CamelModel):
    """The launch-cwd candidate list — ordered ``/work``-relative path strings (D087).

    Each entry is a candidate launch directory in the D087 display form (e.g.
    ``DesignAssistant``, ``DesignAssistant/docs``). Returned by the worker's surface-③ +
    localhost candidate endpoints and proxied by the controller on surface ①.
    """

    cwds: list[str] = Field(default_factory=list)
