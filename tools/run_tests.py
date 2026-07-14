#!/usr/bin/env python3
"""Root test gate — the full cross-project sweep.

The task runner (tools/ai_workflow/task_runner.py) runs `<project>/tools/run_tests.py`
as the deterministic per-task gate; `project: root` tasks get this one — the workspace
gates plus the manual's strict build, and the non-Python projects via their own gate
scripts. Exit 0 = green, nonzero = red; output is plain stdout/stderr (the runner
captures it to `gate_r<N>.log` in the task folder). `kc project test` replaces these
scripts when the migration lands.
"""

import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]

GATES = [
    ("ruff", ["uv", "run", "ruff", "check", "."], REPO_ROOT),
    ("pytest (workspace)",
     ["uv", "run", "--all-packages", "pytest", "-q"], REPO_ROOT),
    ("mkdocs --strict",
     ["uv", "run", "--all-packages", "--group", "manual",
      "mkdocs", "build", "--strict", "-f", "manual/mkdocs.yml"], REPO_ROOT),
    ("worker", [sys.executable, str(REPO_ROOT / "worker/tools/run_tests.py")],
     REPO_ROOT),
    ("vscode-extension",
     [sys.executable, str(REPO_ROOT / "vscode-extension/tools/run_tests.py")],
     REPO_ROOT),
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
