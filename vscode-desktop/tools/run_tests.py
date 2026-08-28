#!/usr/bin/env python3
"""Desktop VS Code extension test gate — a deterministic pass/fail sweep for this
project, run by humans directly (the pipeline gates on `kc project test`, the
manifest's statements). Exit 0 = green, nonzero = red.

`npm test` compiles the subproject first (`pretest` -> `tsc -p .`) and runs the
suite out of the compiled tree under out/, so the extension's devDependencies
have to be installed before this runs; `.kubecoder/project.yaml` declares that
`npm ci` as the component's `setup:` step.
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
