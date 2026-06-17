"""setup-hooks step (worker.md R2.3).

Run the manifest's ``setup:`` commands (e.g. ``uv sync``) in the env's ``cwd`` — the
already-cloned checkout the controller placed under ``/work`` (D045). Each command runs
via the shell; a non-zero exit fails the step (and so blocks readiness).
"""

from __future__ import annotations

import logging
import os

from ..input import WorkerSettings
from ._run import run

logger = logging.getLogger(__name__)


def run_setup_hooks(settings: WorkerSettings) -> None:
    commands = settings.env.setup
    if not commands:
        logger.info("no setup hooks")
        return

    cwd = settings.launch_cwd
    if not cwd.is_dir():
        raise RuntimeError(f"cwd {cwd} does not exist (controller clone missing?)")

    env = {**os.environ, "HOME": str(settings.home)}
    for command in commands:
        run(command, cwd=str(cwd), env=env, shell=True)
