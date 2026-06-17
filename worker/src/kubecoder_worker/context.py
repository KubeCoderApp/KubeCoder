"""The wired-together worker runtime: settings, the setup state machine, and the
capability handlers. Built once at startup and shared by the API + the setup thread.
"""

from __future__ import annotations

from dataclasses import dataclass

from .capabilities.claude_code import ClaudeCode
from .capabilities.code_tunnel import CodeTunnel
from .input import WorkerSettings
from .steps import SetupState


@dataclass
class WorkerContext:
    settings: WorkerSettings
    claude_code: ClaudeCode
    code_tunnel: CodeTunnel
    setup_state: SetupState | None = None  # assigned once the step list is known


def build_context(settings: WorkerSettings) -> WorkerContext:
    return WorkerContext(
        settings=settings,
        claude_code=ClaudeCode(settings),
        code_tunnel=CodeTunnel(settings),
    )
