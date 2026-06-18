"""Shared helpers for Claude's tmux session + the SessionStart record (D041/D061).

The ``SessionStart`` hook records the current session id to a JSON file under the
**per-env** ``/work/.kubecoder``; both the launch/resume logic (``setup/claude.py``) and
the status reporter (``capabilities/claude_code.py``) read it. It lives under ``/work``
(not ``~/.claude``) because the home is shared across all env pods now — two envs would
otherwise clobber each other's resume id. Centralised here so the record path + tmux
session name have one definition.
"""

from __future__ import annotations

import json
import logging
import subprocess
from pathlib import Path

from .input import WorkerSettings

logger = logging.getLogger(__name__)

TMUX_SESSION = "claude"


def session_record_path(settings: WorkerSettings) -> Path:
    return settings.work_root / ".kubecoder" / "session.json"


def read_session_record(settings: WorkerSettings) -> dict[str, object]:
    try:
        return json.loads(session_record_path(settings).read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def tmux_session_alive(name: str = TMUX_SESSION) -> bool:
    try:
        return subprocess.run(["tmux", "has-session", "-t", name], check=False).returncode == 0
    except FileNotFoundError:
        return False
