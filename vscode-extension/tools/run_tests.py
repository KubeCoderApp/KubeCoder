#!/usr/bin/env python3
"""VS Code extension test gate — a deterministic pass/fail sweep for this
project, run by humans directly (the pipeline gates on `kc project test`, the
manifest's statements). Exit 0 = green, nonzero = red. Command is the one this
project's CLAUDE.md states (node --test over test/*.test.js; no install step
needed — the tested modules are dependency-free).
"""

import subprocess
import sys
from pathlib import Path

EXT_DIR = Path(__file__).resolve().parents[1]


def main() -> int:
    print("=== npm test", flush=True)
    if subprocess.run(["npm", "test"], cwd=EXT_DIR).returncode != 0:
        print("GATE RED: npm test", flush=True)
        return 1
    print("GATE GREEN", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
