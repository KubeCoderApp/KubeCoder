"""The claude-code capability (read-only in the MVP — worker-api.md).

Claude's lifecycle is tied to the pod; there are no restart/stop actions. The worker
launches/resumes Claude in tmux during setup (see ``setup/claude.py``) and a
``SessionStart`` hook records the session id to a file under the persisted ``~/.claude``
(D041). This module only *reports* that state: whether the tmux session is alive and
which session id is current.
"""

from __future__ import annotations

import logging
from datetime import datetime

from kubecoder_contracts import ClaudeCodeStatus

from ..input import WorkerSettings
from ..session import TMUX_SESSION, read_session_record, tmux_session_alive

logger = logging.getLogger(__name__)


class ClaudeCode:
    def __init__(self, settings: WorkerSettings) -> None:
        self._settings = settings

    def status(self) -> ClaudeCodeStatus:
        record = read_session_record(self._settings)
        alive = tmux_session_alive()
        last_activity = record.get("lastActivityAt")
        return ClaudeCodeStatus(
            enabled=True,
            session_state="running" if alive else "stopped",
            tmux_session=TMUX_SESSION if alive else None,
            session_id=record.get("sessionId"),  # type: ignore[arg-type]
            resumed_from=record.get("resumedFrom"),  # type: ignore[arg-type]
            last_activity_at=(
                datetime.fromisoformat(last_activity) if isinstance(last_activity, str) else None
            ),
        )
