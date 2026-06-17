"""The startup setup sequence (worker.md R2, post-D045 — no clone step).

``build_steps`` assembles the ordered :class:`~kubecoder_worker.steps.Step` list for an
env: github-auth → setup-hooks → render-claude-md → launch-claude → (optional)
start-tunnel. This module is the single place that defines the order and which steps are
enabled for a given env.
"""

from __future__ import annotations

from ..context import WorkerContext
from ..steps import Step
from .claude import launch_claude, render_and_install_claude
from .github import wire_github_auth
from .hooks import run_setup_hooks

STEP_GITHUB_AUTH = "github-auth"
STEP_SETUP_HOOKS = "setup-hooks"
STEP_RENDER_CLAUDE_MD = "render-claude-md"
STEP_LAUNCH_CLAUDE = "launch-claude"
STEP_START_TUNNEL = "start-tunnel"


def build_steps(context: WorkerContext) -> list[Step]:
    """Ordered setup steps for ``context``."""

    settings = context.settings
    steps = [
        Step(STEP_GITHUB_AUTH, lambda: wire_github_auth(settings)),
        Step(STEP_SETUP_HOOKS, lambda: run_setup_hooks(settings)),
        Step(STEP_RENDER_CLAUDE_MD, lambda: render_and_install_claude(settings)),
        Step(STEP_LAUNCH_CLAUDE, lambda: launch_claude(settings)),
    ]
    # start-tunnel: present only when the tunnel capability is enabled; it runs during
    # setup only if autoStart, otherwise it is reported skipped (started later via the API).
    # A login_required outcome is not a failure — the step succeeds and the state is
    # observable via /status.
    if settings.tunnel_enabled:
        auto_start = bool(settings.env.code_tunnel and settings.env.code_tunnel.auto_start)
        steps.append(
            Step(STEP_START_TUNNEL, lambda: context.code_tunnel.start(), enabled=auto_start)
        )
    return steps
