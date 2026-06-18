#!/usr/bin/env python3
"""Build all members of the KubeCoder uv workspace.

A single `uv sync` resolves and installs every workspace member against the
frozen lockfile, which is all the "build" a pure-Python workspace needs. The
/run-slice pre-flight invokes this to catch dependency drift before any dev
agent starts.
"""

from __future__ import annotations

import sys
from pathlib import Path

from _initd_log import run_step

REPO_ROOT = Path(__file__).resolve().parent.parent

STEPS: list[tuple[str, str, list[str], Path]] = [
    ("workspace", "uv sync", ["uv", "sync", "--all-packages", "--frozen"], REPO_ROOT),
]


def main() -> int:
    for component, action, cmd, cwd in STEPS:
        if run_step(component, action, cmd, cwd) != 0:
            return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
