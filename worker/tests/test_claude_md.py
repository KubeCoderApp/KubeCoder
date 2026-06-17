from __future__ import annotations

from kubecoder_worker.claude_md import ClaudeMdContext, render_claude_md


def _ctx(
    *,
    env_id: str = "pvginkel-designassistant-a3efb1",
    cwd: str = "DesignAssistant",
    github_level: str = "rw",
    code_tunnel_auto_start: bool = False,
    facts: list[str] | None = None,
) -> ClaudeMdContext:
    return ClaudeMdContext(
        env_id=env_id,
        cwd=cwd,
        github_level=github_level,
        code_tunnel_auto_start=code_tunnel_auto_start,
        facts=facts or [],
    )


def test_renders_env_id_and_cwd() -> None:
    out = render_claude_md(_ctx())
    assert "pvginkel-designassistant-a3efb1" in out
    assert "/work/DesignAssistant" in out


def test_github_level_conditionals() -> None:
    assert "read-write" in render_claude_md(_ctx(github_level="rw"))
    assert "read-only" in render_claude_md(_ctx(github_level="ro"))
    none_out = render_claude_md(_ctx(github_level="none"))
    assert "no** GitHub" in none_out
    assert "read-write" not in none_out


def test_tunnel_autostart_conditional() -> None:
    assert "started automatically" in render_claude_md(_ctx(code_tunnel_auto_start=True))
    assert "on demand" in render_claude_md(_ctx(code_tunnel_auto_start=False))


def test_facts_block() -> None:
    out = render_claude_md(_ctx(facts=["The web app serves on :5000.", "Postgres on :5432."]))
    assert "## Project facts" in out
    assert "- The web app serves on :5000." in out
    assert "- Postgres on :5432." in out
    # absent when no facts
    assert "## Project facts" not in render_claude_md(_ctx(facts=[]))
