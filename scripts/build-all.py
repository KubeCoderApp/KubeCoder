#!/usr/bin/env python3
"""Build all members of the KubeCoder workspace.

The Python members build with a single `uv sync` against the frozen lockfile.
The worker is a native static Go binary, so its build is a `go build ./...`
over every package under `worker/`. The /run-slice pre-flight invokes this to
catch dependency drift *and* Go compile breakage before any dev agent starts.

`go build` runs with GOFLAGS=-buildvcs=false to mirror CI: the workspace can be
owned by a different uid than the build user, so git refuses with "dubious
ownership" and stamping the cmd/worker main package would otherwise fail.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

from _initd_log import run_step

REPO_ROOT = Path(__file__).resolve().parent.parent

# Disable Go's VCS stamping for every Go step below — see module docstring.
os.environ["GOFLAGS"] = "-buildvcs=false"

STEPS: list[tuple[str, str, list[str], Path]] = [
    ("workspace", "uv sync", ["uv", "sync", "--all-packages", "--frozen"], REPO_ROOT),
    ("worker", "go build", ["go", "build", "./..."], REPO_ROOT / "worker"),
]


def main() -> int:
    for component, action, cmd, cwd in STEPS:
        if run_step(component, action, cmd, cwd) != 0:
            return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
