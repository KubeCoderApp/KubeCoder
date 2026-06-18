"""render-claude-md + launch-claude steps (worker.md R2.4, D041/D049/D061).

- render: write ``~/.claude/CLAUDE.md`` from the Jinja2 template (D054) and install a
  ``SessionStart`` hook in ``~/.claude/settings.json`` that records the session id to the
  **per-env** ``/work/.kubecoder`` folder (the home is shared now, so the resume id must be
  per-env — D061).
- launch: start Claude in tmux from ``cwd`` with ``--dangerously-skip-permissions``;
  resume the recorded session id if present, else a fresh session — no ``--continue``
  (D049). Launched via a login shell so PATH/env match the operator's attach session
  (Claude lives on the ``ubuntu`` user's PATH). After launching we confirm the tmux
  session actually stayed up: ``--resume`` of a non-resumable id (e.g. a recorded session
  with no transcript) exits immediately and tears the session down, so on that failure we
  fall back to a fresh session (D049's "resume if possible, else fresh"); a launch that
  still won't stay up raises, so ``launch-claude`` fails on ``/readyz`` instead of going
  Ready over a dead session.
"""

from __future__ import annotations

import json
import logging
import os
import shlex
import time
from pathlib import Path

from ..claude_md import ClaudeMdContext, render_claude_md
from ..input import WorkerSettings
from ..session import (
    TMUX_SESSION,
    read_session_record,
    session_record_path,
    tmux_session_alive,
)
from ._run import run

logger = logging.getLogger(__name__)


def _hook_script(record_path: Path) -> str:
    """The SessionStart hook: records the current session id to ``record_path`` on every
    startup/resume so the worker can ``--resume`` it after a pod restart (D041).
    ``resumedFrom`` is set only when Claude actually resumed."""
    return f"""#!/bin/sh
set -eu
RECORD="{record_path}"
mkdir -p "$(dirname "$RECORD")"
input="$(cat)"
ts="$(date -u +%Y-%m-%dT%H:%M:%SZ)"
printf '%s' "$input" | jq --arg ts "$ts" '{{
  sessionId: .session_id,
  resumedFrom: (if .source == "resume" then .session_id else null end),
  cwd: .cwd,
  source: .source,
  lastActivityAt: $ts
}}' > "$RECORD.tmp" && mv "$RECORD.tmp" "$RECORD"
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


def _write_claude_settings(settings_path: Path, hook_path: Path) -> None:
    """Write ~/.claude/settings.json: the SessionStart hook (D041) + suppress the
    bypass-permissions warning so ``--dangerously-skip-permissions`` launches unattended.

    ``skipDangerousModePermissionPrompt`` is the supported way to pre-accept the one-time
    bypass-mode warning (without it Claude blocks on an interactive prompt that the flag
    does not cover). Merges into any existing settings.
    """

    data: dict[str, object] = {}
    if settings_path.exists():
        try:
            data = json.loads(settings_path.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            data = {}
    hooks = data.setdefault("hooks", {})
    assert isinstance(hooks, dict)
    hooks["SessionStart"] = [{"hooks": [{"type": "command", "command": str(hook_path)}]}]
    data["skipDangerousModePermissionPrompt"] = True
    settings_path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")


def seed_launcher_config(settings: WorkerSettings) -> None:
    """Merge the unattended-launch flags into ``~/.claude.json`` so Claude launches fully
    unattended (D041), **preserving** the operator's MCP config + every existing entry (D061).

    ``~/.claude.json`` now lives in the shared, persistent ZFS home and is where the operator
    configures MCP servers (the system does not manage MCPs). So this is a **per-start merge**,
    never an overwrite: read the file, set only the keys Claude's first run blocks on, write it
    back. Claude otherwise blocks on prompts that ``--dangerously-skip-permissions`` does not
    cover: the theme/onboarding picker, the per-folder trust dialog, and the bypass-permissions
    warning. We mark them done: ``hasCompletedOnboarding`` + a ``theme`` (onboarding),
    ``numStartups >= 1`` (the bypass warning is first-run-only), and
    ``projects[cwd].hasTrustDialogAccepted`` (folder trust for this env's cwd). Running it on
    every start re-asserts this env's trust entry without disturbing other envs' entries or the
    MCP config in the shared file.
    """

    path = settings.home / ".claude.json"
    data: dict[str, object] = {}
    if path.exists():
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            data = {}

    data["hasCompletedOnboarding"] = True
    data.setdefault("theme", "dark")
    startups = data.get("numStartups")
    if not isinstance(startups, int) or startups < 1:
        data["numStartups"] = 1

    projects = data.setdefault("projects", {})
    assert isinstance(projects, dict)
    project = projects.setdefault(str(settings.launch_cwd), {})
    assert isinstance(project, dict)
    project["hasTrustDialogAccepted"] = True
    project["hasCompletedProjectOnboarding"] = True

    path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    logger.info("seeded %s for unattended launch", path)


def render_and_install_claude(settings: WorkerSettings) -> None:
    seed_launcher_config(settings)
    # No credential seeding (D061): the shared claude.ai credential already lives in the
    # shared home at ~/.claude/.credentials.json (operator-seeded; Claude refreshes in place).

    claude_dir = settings.home / ".claude"
    (claude_dir / "kubecoder").mkdir(parents=True, exist_ok=True)

    (claude_dir / "CLAUDE.md").write_text(
        render_claude_md(_claude_md_context(settings)), encoding="utf-8"
    )

    hook_path = claude_dir / "kubecoder" / "record_session.sh"
    hook_path.write_text(_hook_script(session_record_path(settings)), encoding="utf-8")
    hook_path.chmod(0o755)

    _write_claude_settings(claude_dir / "settings.json", hook_path)
    logger.info("rendered CLAUDE.md + wrote settings (hook + skip-bypass-prompt) in %s", claude_dir)


def build_claude_command(settings: WorkerSettings, session_id: str | None) -> list[str]:
    """The tmux command that launches (or resumes) Claude in ``cwd``."""

    claude = "claude --dangerously-skip-permissions"
    if session_id:
        claude = f"claude --resume {shlex.quote(session_id)} --dangerously-skip-permissions"
    inner = f"cd {shlex.quote(str(settings.launch_cwd))} && exec {claude}"
    return ["tmux", "new-session", "-d", "-s", TMUX_SESSION, "bash", "-lc", inner]


# How long to watch a freshly-launched tmux session before trusting it stayed up. ``tmux
# new-session -d`` returns success the instant the detached session is created, so its exit
# code says nothing about whether Claude survived; a failed ``--resume`` exits within a
# fraction of a second and the session dies. Poll across this window (bailing the moment it
# dies) to tell a healthy launch from one that immediately collapsed.
_LAUNCH_SETTLE_SECONDS = 3.0
_LAUNCH_POLL_SECONDS = 0.25


def _launch_tmux(settings: WorkerSettings, session_id: str | None) -> None:
    run(build_claude_command(settings, session_id), env={**os.environ, "HOME": str(settings.home)})


def _session_survived(
    settle: float = _LAUNCH_SETTLE_SECONDS, poll: float = _LAUNCH_POLL_SECONDS
) -> bool:
    """True if the tmux session is still alive after a short settling window."""

    deadline = time.monotonic() + settle
    while time.monotonic() < deadline:
        if not tmux_session_alive():
            return False
        time.sleep(poll)
    return tmux_session_alive()


def launch_claude(settings: WorkerSettings) -> None:
    if tmux_session_alive():
        logger.info("tmux session %s already running; leaving it", TMUX_SESSION)
        return

    session_id = read_session_record(settings).get("sessionId")
    sid = session_id if isinstance(session_id, str) and session_id else None
    logger.info("launching Claude in tmux (%s)", "resume" if sid else "fresh")
    _launch_tmux(settings, sid)
    if _session_survived():
        return

    # A --resume of a non-resumable session (e.g. transcript-less: the prior session was
    # idle / never interacted with, so Claude wrote nothing under ~/.claude/projects) exits
    # immediately and the detached tmux session dies. Fall back to a fresh session — D049's
    # intent is "resume if possible, else fresh".
    if sid is not None:
        logger.warning("resume of session %s did not survive; relaunching Claude fresh", sid)
        _launch_tmux(settings, None)
        if _session_survived():
            return

    # A fresh launch that still won't stay up is a real failure: raise so the launch-claude
    # step fails and /readyz reports it, instead of going Ready over a dead session.
    raise RuntimeError(f"Claude tmux session {TMUX_SESSION!r} did not survive launch")
