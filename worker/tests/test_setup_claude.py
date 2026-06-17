from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path

from kubecoder_worker.input import WorkerSettings
from kubecoder_worker.setup.claude import (
    build_claude_command,
    render_and_install_claude,
)


def test_render_writes_claude_md_hook_and_settings(
    make_settings: Callable[..., WorkerSettings], tmp_path: Path
) -> None:
    settings = make_settings(home=tmp_path)
    render_and_install_claude(settings)

    claude_md = (tmp_path / ".claude" / "CLAUDE.md").read_text(encoding="utf-8")
    assert settings.env.env_id in claude_md

    hook = tmp_path / ".claude" / "kubecoder" / "record_session.sh"
    assert hook.exists()
    assert hook.stat().st_mode & 0o111  # executable

    settings_json = json.loads((tmp_path / ".claude" / "settings.json").read_text())
    entry = settings_json["hooks"]["SessionStart"][0]["hooks"][0]
    assert entry["type"] == "command"
    assert entry["command"] == str(hook)


def test_render_merges_existing_settings(
    make_settings: Callable[..., WorkerSettings], tmp_path: Path
) -> None:
    claude_dir = tmp_path / ".claude"
    claude_dir.mkdir(parents=True)
    (claude_dir / "settings.json").write_text(json.dumps({"theme": "dark"}))

    render_and_install_claude(make_settings(home=tmp_path))

    merged = json.loads((claude_dir / "settings.json").read_text())
    assert merged["theme"] == "dark"  # preserved
    assert "SessionStart" in merged["hooks"]


def test_build_claude_command_fresh_vs_resume(
    make_settings: Callable[..., WorkerSettings],
) -> None:
    settings = make_settings()  # cwd "proj", work_root /work

    fresh = build_claude_command(settings, None)
    assert fresh[:5] == ["tmux", "new-session", "-d", "-s", "claude"]
    inner_fresh = fresh[-1]
    assert "cd /work/proj" in inner_fresh
    assert "claude --dangerously-skip-permissions" in inner_fresh
    assert "--resume" not in inner_fresh

    resume = build_claude_command(settings, "8c1f-abc")
    assert "claude --resume 8c1f-abc --dangerously-skip-permissions" in resume[-1]
