from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path

import pytest

import kubecoder_worker.setup.claude as claude_mod
from kubecoder_worker.input import WorkerSettings
from kubecoder_worker.setup.claude import (
    build_claude_command,
    render_and_install_claude,
    seed_launcher_config,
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
    # suppress the bypass-permissions warning so the flag launches unattended
    assert settings_json["skipDangerousModePermissionPrompt"] is True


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


def test_seed_launcher_config_writes_unattended_flags(
    make_settings: Callable[..., WorkerSettings], tmp_path: Path
) -> None:
    seed_launcher_config(make_settings(home=tmp_path))  # cwd "proj" → /work/proj
    data = json.loads((tmp_path / ".claude.json").read_text())
    assert data["hasCompletedOnboarding"] is True
    assert data["theme"]
    assert data["numStartups"] >= 1
    assert data["projects"]["/work/proj"]["hasTrustDialogAccepted"] is True


def test_seed_launcher_config_merges_existing(
    make_settings: Callable[..., WorkerSettings], tmp_path: Path
) -> None:
    # the image bakes a ~/.claude.json with machine/install fields that must survive
    (tmp_path / ".claude.json").write_text(
        json.dumps({"installMethod": "native", "machineID": "abc", "numStartups": 0})
    )
    seed_launcher_config(make_settings(home=tmp_path))
    data = json.loads((tmp_path / ".claude.json").read_text())
    assert data["installMethod"] == "native"
    assert data["machineID"] == "abc"
    assert data["numStartups"] >= 1  # bumped from 0
    assert data["hasCompletedOnboarding"] is True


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


# --- launch_claude: resume → survival check → fresh fallback (Trello #21) -------------


def _patch_launch(
    monkeypatch: pytest.MonkeyPatch, *, record: dict[str, object], survived: list[bool]
) -> list[list[str]]:
    """Stub out tmux/record I/O for launch_claude and capture the commands it runs.

    ``survived`` is consumed one entry per launch attempt (resume, then fresh).
    """

    calls: list[list[str]] = []
    survivals = iter(survived)
    monkeypatch.setattr(claude_mod, "tmux_session_alive", lambda: False)  # not already running
    monkeypatch.setattr(claude_mod, "read_session_record", lambda _s: record)
    monkeypatch.setattr(claude_mod, "run", lambda cmd, **_kw: calls.append(cmd))
    monkeypatch.setattr(claude_mod, "_session_survived", lambda: next(survivals))
    return calls


def test_launch_claude_resume_survives(
    make_settings: Callable[..., WorkerSettings], monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = _patch_launch(monkeypatch, record={"sessionId": "sess-1"}, survived=[True])
    claude_mod.launch_claude(make_settings())
    # resumed once, stayed up → no fresh fallback
    assert len(calls) == 1
    assert "--resume sess-1" in calls[0][-1]


def test_launch_claude_resume_falls_back_to_fresh(
    make_settings: Callable[..., WorkerSettings], monkeypatch: pytest.MonkeyPatch
) -> None:
    # resume dies (transcript-less), fresh survives
    calls = _patch_launch(monkeypatch, record={"sessionId": "sess-1"}, survived=[False, True])
    claude_mod.launch_claude(make_settings())
    assert len(calls) == 2
    assert "--resume sess-1" in calls[0][-1]
    assert "--resume" not in calls[1][-1]  # second attempt is a fresh launch


def test_launch_claude_fresh_failure_raises(
    make_settings: Callable[..., WorkerSettings], monkeypatch: pytest.MonkeyPatch
) -> None:
    # no recorded session → fresh from the start; a fresh launch that won't stay up must fail
    # the step (no false-positive Ready), with no pointless second attempt.
    calls = _patch_launch(monkeypatch, record={}, survived=[False])
    with pytest.raises(RuntimeError, match="did not survive"):
        claude_mod.launch_claude(make_settings())
    assert len(calls) == 1


def test_launch_claude_resume_and_fresh_failure_raises(
    make_settings: Callable[..., WorkerSettings], monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = _patch_launch(monkeypatch, record={"sessionId": "sess-1"}, survived=[False, False])
    with pytest.raises(RuntimeError, match="did not survive"):
        claude_mod.launch_claude(make_settings())
    assert len(calls) == 2  # resume, then fresh, then give up


def test_launch_claude_skips_when_already_running(
    make_settings: Callable[..., WorkerSettings], monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[list[str]] = []
    monkeypatch.setattr(claude_mod, "tmux_session_alive", lambda: True)
    monkeypatch.setattr(claude_mod, "run", lambda cmd, **_kw: calls.append(cmd))
    claude_mod.launch_claude(make_settings())
    assert calls == []  # left the running session alone


class _FakeClock:
    """Deterministic monotonic clock: ``sleep`` advances ``monotonic`` instead of waiting."""

    def __init__(self) -> None:
        self.now = 0.0

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += seconds


def test_session_survived_detects_early_death(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(claude_mod, "time", _FakeClock())
    alive = iter([True, True, False])  # alive at first, then the resume collapses
    monkeypatch.setattr(claude_mod, "tmux_session_alive", lambda: next(alive))
    assert claude_mod._session_survived(settle=1.0, poll=0.25) is False


def test_session_survived_true_when_stays_up(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(claude_mod, "time", _FakeClock())
    monkeypatch.setattr(claude_mod, "tmux_session_alive", lambda: True)
    assert claude_mod._session_survived(settle=0.5, poll=0.25) is True
