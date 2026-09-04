#!/usr/bin/env python3
"""Root test gate — the full cross-project sweep, run by humans directly: the
workspace gates plus the manual's strict build, and the non-Python projects via
their own gate scripts. The pipeline gates on `kc project test` (the
manifest's per-component statements) instead. Exit 0 = green, nonzero = red.
"""

import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]

GATES = [
    ("ruff check", ["uv", "run", "ruff", "check", "."], REPO_ROOT),
    ("ruff format", ["uv", "run", "ruff", "format", "--check", "."], REPO_ROOT),
    ("pytest (workspace)", ["uv", "run", "--all-packages", "pytest"], REPO_ROOT),
    (
        "mkdocs --strict",
        [
            "uv",
            "run",
            "--all-packages",
            "--group",
            "manual",
            "mkdocs",
            "build",
            "--strict",
            "-f",
            "manual/mkdocs.yml",
        ],
        REPO_ROOT,
    ),
    ("worker", [sys.executable, str(REPO_ROOT / "worker/tools/run_tests.py")], REPO_ROOT),
    (
        "vscode-extension",
        [sys.executable, str(REPO_ROOT / "vscode-extension/tools/run_tests.py")],
        REPO_ROOT,
    ),
    (
        "vscode-desktop",
        [sys.executable, str(REPO_ROOT / "vscode-desktop/tools/run_tests.py")],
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
