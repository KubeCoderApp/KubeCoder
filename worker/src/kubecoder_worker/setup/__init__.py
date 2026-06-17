"""The startup setup sequence (worker.md R2, post-D045 — no clone step).

``build_steps`` assembles the ordered :class:`~kubecoder_worker.steps.Step` list for an
env. The individual step implementations (github auth, setup hooks, claude render +
launch, tunnel start) are added alongside their modules; this module is the single place
that defines the order and which steps are enabled for a given env.
"""

from __future__ import annotations

from ..context import WorkerContext
from ..steps import Step

STEP_GITHUB_AUTH = "github-auth"
STEP_SETUP_HOOKS = "setup-hooks"
STEP_RENDER_CLAUDE_MD = "render-claude-md"
STEP_LAUNCH_CLAUDE = "launch-claude"
STEP_START_TUNNEL = "start-tunnel"


def build_steps(context: WorkerContext) -> list[Step]:
    """Ordered setup steps for ``context``. Step bodies are wired in as they land."""

    # Step implementations are added with their modules (setup/github.py, hooks.py,
    # claude.py and the code-tunnel capability). Until then there are no steps to run.
    _ = context
    return []
