#!/usr/bin/env python3
"""Contracts test gate — a deterministic pass/fail sweep for this package, run
by humans directly (the pipeline gates on `kc project test`, the manifest's
statements). Exit 0 = green, nonzero = red. Commands are the ones this
package's CLAUDE.md states.
"""

import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[3]

GATES = [
    ("ruff check", ["uv", "run", "ruff", "check", "."], REPO_ROOT),
    ("ruff format", ["uv", "run", "ruff", "format", "--check", "."], REPO_ROOT),
    (
        "pytest kubecoder-contracts",
        ["uv", "run", "--all-packages", "pytest", "packages/kubecoder-contracts"],
        REPO_ROOT,
    ),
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
