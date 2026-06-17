"""Render ``~/.claude/CLAUDE.md`` from a single editable Jinja2 template (D035, D054).

The operator maintains one ``templates/CLAUDE.md.j2`` with capability conditionals
rather than a set of snippets combined in code. The template ships as package data, so
it is present even when the worker is installed as a wheel and mapped into the pod via
the init container (D036).
"""

from __future__ import annotations

from dataclasses import dataclass
from importlib.resources import files

from jinja2 import Environment

_TEMPLATE_NAME = "CLAUDE.md.j2"


@dataclass(frozen=True)
class ClaudeMdContext:
    """The variables exposed to ``CLAUDE.md.j2`` (see the template header)."""

    env_id: str
    cwd: str
    github_level: str  # none | ro | rw
    code_tunnel_auto_start: bool
    facts: list[str]


def _load_template_source() -> str:
    return (files("kubecoder_worker") / "templates" / _TEMPLATE_NAME).read_text(encoding="utf-8")


def render_claude_md(ctx: ClaudeMdContext) -> str:
    """Render the CLAUDE.md template against ``ctx`` and return the markdown text."""

    env = Environment(
        autoescape=False,  # markdown, not HTML
        trim_blocks=True,
        lstrip_blocks=True,
        keep_trailing_newline=True,
    )
    template = env.from_string(_load_template_source())
    return template.render(
        env_id=ctx.env_id,
        cwd=ctx.cwd,
        github_level=ctx.github_level,
        code_tunnel_auto_start=ctx.code_tunnel_auto_start,
        facts=list(ctx.facts),
    )
