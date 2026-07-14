#!/usr/bin/env python3
"""Controller test gate — run by the task runner as the deterministic per-task
gate (see tools/ai_workflow/task_runner.py); humans run it the same way.
Exit 0 = green, nonzero = red. Commands are the ones controller/CLAUDE.md states.
"""

import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]

GATES = [
    ("ruff", ["uv", "run", "ruff", "check", "."], REPO_ROOT),
    ("pytest controller",
     ["uv", "run", "--all-packages", "pytest", "-q", "controller"], REPO_ROOT),
]


def main() -> int:
    failed = []
    for name, cmd, cwd in GATES:
        print(f"=== {name}: {' '.join(cmd)}", flush=True)
        if subprocess.run(cmd, cwd=cwd).returncode != 0:
            failed.append(name)
    if failed:
        print(f"GATE RED: {', '.join(failed)}", flush=True)
        return 1
    print("GATE GREEN", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
