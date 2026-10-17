#!/usr/bin/env python3
"""Worker test gate — a deterministic pass/fail sweep for this module, run
where Go is on PATH (the pipeline gates on the `kc project` verbs, the
manifest's statements). Exit 0 = green, nonzero = red. Commands are the ones
worker/CLAUDE.md states, run from worker/. gofmt is special-cased: it exits 0
even when files need formatting, so non-empty output is the failure signal.
"""

import shutil
import subprocess
import sys
from pathlib import Path

WORKER_DIR = Path(__file__).resolve().parents[1]

GATES = [
    ("go vet", ["go", "vet", "./..."]),
    ("go build", ["go", "build", "./..."]),
    ("go test", ["go", "test", "-race", "./..."]),
]


def main() -> int:
    if shutil.which("gofmt") is None:
        print(
            "GATE RED: gofmt is not on PATH — run kc project lint|build|test --project worker",
            flush=True,
        )
        return 1

    failed = []

    print("=== gofmt: gofmt -l .", flush=True)
    fmt = subprocess.run(["gofmt", "-l", "."], cwd=WORKER_DIR, capture_output=True, text=True)
    if fmt.returncode != 0 or fmt.stdout.strip():
        print(fmt.stdout + fmt.stderr, flush=True)
        failed.append("gofmt")

    for name, cmd in GATES:
        print(f"=== {name}: {' '.join(cmd)}", flush=True)
        if subprocess.run(cmd, cwd=WORKER_DIR).returncode != 0:
            failed.append(name)

    if failed:
        print(f"GATE RED: {', '.join(failed)}", flush=True)
        return 1
    print("GATE GREEN", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
