#!/usr/bin/env python3
"""Desktop VS Code extension test gate — a deterministic pass/fail sweep for this
project, run by humans directly (the pipeline gates on `kc project test`, the
manifest's statements). Exit 0 = green, nonzero = red.

The two steps mirror the component's `test:` list in `.kubecoder/project.yaml`.
`npm test` compiles the subproject first (`pretest` -> `tsc -p .`) and runs the
suite out of the compiled tree under out/; `npm run typecheck` is the contracts
drift gate's TypeScript half. Both need the extension's devDependencies, which
the manifest's `setup:` step (`npm install --no-audit`) installs.
"""

import subprocess
import sys
from pathlib import Path

EXT_DIR = Path(__file__).resolve().parents[1]


STEPS = (["npm", "test"], ["npm", "run", "typecheck"])


def main() -> int:
    for step in STEPS:
        label = " ".join(step)
        print("=== " + label, flush=True)
        if subprocess.run(step, cwd=EXT_DIR).returncode != 0:
            print("GATE RED: " + label, flush=True)
            return 1
    print("GATE GREEN", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
