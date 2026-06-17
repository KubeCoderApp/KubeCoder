"""render-claude-md + launch-claude steps (worker.md R2.4, D041/D049).

- render: write ``~/.claude/CLAUDE.md`` from the Jinja2 template (D054) and install a
  ``SessionStart`` hook in ``~/.claude/settings.json`` that records the session id to the
  persisted ``claude/`` folder.
- launch: start Claude in tmux from ``cwd`` with ``--dangerously-skip-permissions``;
  resume the recorded session id if present, else a fresh session — no ``--continue``
  (D049). Launched via a login shell so PATH/env match the operator's attach session
  (Claude lives on the ``ubuntu`` user's PATH).
"""

from __future__ import annotations

import json
import logging
import os
import shlex
from pathlib import Path

from ..claude_md import ClaudeMdContext, render_claude_md
from ..input import WorkerSettings
from ..session import TMUX_SESSION, read_session_record, tmux_session_alive
from ._run import run

logger = logging.getLogger(__name__)

# Records the current session id on every startup/resume so the worker can --resume it
# after a pod restart (D041). resumedFrom is set only when Claude actually resumed.
HOOK_SCRIPT = """#!/bin/sh
set -eu
RECORD="$HOME/.claude/kubecoder/session.json"
mkdir -p "$(dirname "$RECORD")"
input="$(cat)"
ts="$(date -u +%Y-%m-%dT%H:%M:%SZ)"
printf '%s' "$input" | jq --arg ts "$ts" '{
  sessionId: .session_id,
  resumedFrom: (if .source == "resume" then .session_id else null end),
  cwd: .cwd,
  source: .source,
  lastActivityAt: $ts
}' > "$RECORD.tmp" && mv "$RECORD.tmp" "$RECORD"
"""


def _claude_md_context(settings: WorkerSettings) -> ClaudeMdContext:
    ct = settings.env.code_tunnel
    return ClaudeMdContext(
        env_id=settings.env.env_id,
        cwd=settings.env.cwd,
        github_level=settings.env.github.level.value,
        code_tunnel_auto_start=bool(ct and ct.auto_start),
        facts=list(settings.env.preamble.facts),
    )


def _install_session_start_hook(settings_path: Path, hook_path: Path) -> None:
    data: dict[str, object] = {}
    if settings_path.exists():
        try:
            data = json.loads(settings_path.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            data = {}
    hooks = data.setdefault("hooks", {})
    assert isinstance(hooks, dict)
    hooks["SessionStart"] = [{"hooks": [{"type": "command", "command": str(hook_path)}]}]
    settings_path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")


def render_and_install_claude(settings: WorkerSettings) -> None:
    claude_dir = settings.home / ".claude"
    (claude_dir / "kubecoder").mkdir(parents=True, exist_ok=True)

    (claude_dir / "CLAUDE.md").write_text(
        render_claude_md(_claude_md_context(settings)), encoding="utf-8"
    )

    hook_path = claude_dir / "kubecoder" / "record_session.sh"
    hook_path.write_text(HOOK_SCRIPT, encoding="utf-8")
    hook_path.chmod(0o755)

    _install_session_start_hook(claude_dir / "settings.json", hook_path)
    logger.info("rendered CLAUDE.md + installed SessionStart hook in %s", claude_dir)


def build_claude_command(settings: WorkerSettings, session_id: str | None) -> list[str]:
    """The tmux command that launches (or resumes) Claude in ``cwd``."""

    claude = "claude --dangerously-skip-permissions"
    if session_id:
        claude = f"claude --resume {shlex.quote(session_id)} --dangerously-skip-permissions"
    inner = f"cd {shlex.quote(str(settings.launch_cwd))} && exec {claude}"
    return ["tmux", "new-session", "-d", "-s", TMUX_SESSION, "bash", "-lc", inner]


def launch_claude(settings: WorkerSettings) -> None:
    if tmux_session_alive():
        logger.info("tmux session %s already running; leaving it", TMUX_SESSION)
        return

    session_id = read_session_record(settings).get("sessionId")
    sid = session_id if isinstance(session_id, str) and session_id else None
    logger.info("launching Claude in tmux (%s)", "resume" if sid else "fresh")
    run(build_claude_command(settings, sid), env={**os.environ, "HOME": str(settings.home)})
