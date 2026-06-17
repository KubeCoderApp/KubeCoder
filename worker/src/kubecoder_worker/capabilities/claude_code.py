"""The claude-code capability (read-only in the MVP — worker-api.md).

Claude's lifecycle is tied to the pod; there are no restart/stop actions. The worker
launches/resumes Claude in tmux during setup (see ``setup/claude.py``) and a
``SessionStart`` hook records the session id to a file under the persisted ``~/.claude``
(D041). This module only *reports* that state: whether the tmux session is alive and
which session id is current.
"""

from __future__ import annotations

import json
import logging
import subprocess
from datetime import datetime
from pathlib import Path

from kubecoder_contracts import ClaudeCodeStatus

from ..input import WorkerSettings

logger = logging.getLogger(__name__)

TMUX_SESSION = "claude"


def session_record_path(settings: WorkerSettings) -> Path:
    """Where the SessionStart hook records the current session (persisted with ~/.claude)."""

    return settings.home / ".claude" / "kubecoder" / "session.json"


def _tmux_session_alive(name: str) -> bool:
    try:
        return subprocess.run(["tmux", "has-session", "-t", name], check=False).returncode == 0
    except FileNotFoundError:
        return False


class ClaudeCode:
    def __init__(self, settings: WorkerSettings) -> None:
        self._settings = settings

    def _read_record(self) -> dict[str, object]:
        try:
            return json.loads(session_record_path(self._settings).read_text(encoding="utf-8"))
        except (FileNotFoundError, json.JSONDecodeError):
            return {}

    def status(self) -> ClaudeCodeStatus:
        record = self._read_record()
        alive = _tmux_session_alive(TMUX_SESSION)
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
