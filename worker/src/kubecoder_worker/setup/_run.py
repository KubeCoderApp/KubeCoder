"""Thin subprocess wrapper for setup steps: logs the command, captures output, and
raises a useful error (including stderr) on failure so the message lands on /readyz.
"""

from __future__ import annotations

import logging
import subprocess

logger = logging.getLogger(__name__)


def run(
    cmd: list[str] | str,
    *,
    cwd: str | None = None,
    env: dict[str, str] | None = None,
    shell: bool = False,
) -> subprocess.CompletedProcess[str]:
    printable = cmd if isinstance(cmd, str) else " ".join(cmd)
    logger.info("run: %s%s", printable, f" (cwd={cwd})" if cwd else "")
    proc = subprocess.run(
        cmd,
        cwd=cwd,
        env=env,
        shell=shell,
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip()
        raise RuntimeError(f"command failed ({proc.returncode}): {printable}\n{detail}")
    return proc
