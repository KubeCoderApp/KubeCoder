#!/usr/bin/env python3
"""Pre-flight checks before running a slice.

Bundles the full workspace build and every subproject's test-harness check into
one script. Silent on success; on failure, dumps the buffered output of every
check (the OK lines for earlier checks plus the captured output from the failing
step). The /run-slice pre-flight (Step 1) invokes this before any dev agent
starts, so environment drift is caught up front rather than surfacing mid-slice.

The flow — build, then test-harness readiness — is the load-bearing part. The
build step delegates to `build-all.py` (`uv sync` for the Python members plus a
`go build ./...` of the native Go worker). Readiness then covers EVERY
subproject's harness, because "the full suite" here is three commands, not one:
pytest for the Python members, `go test` for the worker, `npm test` for the VS
Code extension. A slice that only ever sees pytest green is a slice that finds
the other two broken halfway through.

Each harness is checked the cheapest way that still proves it can run:

  * pytest — `--co` gathers every member's tests; the Python suite has
    historically broken at gather time (a bad import, a missing dependency).
  * worker — `go test -run '^$'` COMPILES every test binary and runs nothing.
    `go build ./...` in the build step cannot cover this: it ignores _test.go
    files entirely, so a test file that does not compile passes the build and
    fails mid-slice.
  * vscode-extension — `node --test` has no collect-only mode and the whole
    suite runs in ~1.5s, so it is simply run.
"""

from __future__ import annotations

import io
import os
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPT_DIR = REPO_ROOT / "scripts"

STATUS_COL = 60


def write_status(buf: io.StringIO, component: str, action: str, ok: bool) -> None:
    label = f"[{component}] {action}"
    padding = max(1, STATUS_COL - len(label))
    buf.write(label + " " * padding)
    buf.write("[  OK  ]\n" if ok else "[FAILED]\n")


def append(buf: io.StringIO, text: str | None) -> None:
    if not text:
        return
    buf.write(text)
    if not text.endswith("\n"):
        buf.write("\n")


def run_init_d(
    buf: io.StringIO,
    component: str,
    action: str,
    cmd: list[str],
    cwd: Path,
    timeout: float | None = None,
) -> int:
    try:
        result = subprocess.run(
            cmd, cwd=cwd, capture_output=True, text=True, timeout=timeout
        )
    except subprocess.TimeoutExpired as e:
        write_status(buf, component, action, ok=False)
        buf.write(f"timed out after {timeout}s\n")
        append(buf, e.stdout)
        append(buf, e.stderr)
        return 124
    write_status(buf, component, action, ok=result.returncode == 0)
    if result.returncode != 0:
        append(buf, result.stdout)
        append(buf, result.stderr)
    return result.returncode


def run_passthrough(buf: io.StringIO, cmd: list[str], cwd: Path) -> int:
    """Run a command and capture its output verbatim into buf.

    Used for build-all.py, which emits its own init.d-style status lines.
    """
    result = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True)
    append(buf, result.stdout)
    append(buf, result.stderr)
    return result.returncode


def main() -> int:
    buf = io.StringIO()

    # Hard gate: a slice never starts on a dirty working tree. The task
    # runner enforces the same; failing here surfaces it before any build.
    dirty = subprocess.run(
        ["git", "status", "--porcelain"], cwd=REPO_ROOT,
        capture_output=True, text=True,
    ).stdout.strip()
    write_status(buf, "workspace", "clean working tree", ok=not dirty)
    if dirty:
        buf.write(dirty + "\n")
        buf.write("commit or stash before running a slice\n")
        sys.stdout.write(buf.getvalue())
        return 1

    rc = run_passthrough(
        buf, ["python3", str(SCRIPT_DIR / "build-all.py")], REPO_ROOT
    )
    if rc != 0:
        sys.stdout.write(buf.getvalue())
        return rc

    # Test-harness readiness, one check per harness — see the module docstring for
    # why each is the check it is. The Python members share one pytest config, so a
    # single collection pass at the root covers all of them at once.
    #
    # GOFLAGS mirrors build-all.py: the workspace can be owned by a different uid
    # than the build user, so git refuses to stamp with "dubious ownership".
    os.environ["GOFLAGS"] = "-buildvcs=false"
    checks: list[tuple[str, str, list[str], Path]] = [
        ("workspace", "pytest --co",
         ["uv", "run", "--no-sync", "pytest", "--co", "-q"], REPO_ROOT),
        ("worker", "go test compile",
         ["go", "test", "-run", "^$", "./..."], REPO_ROOT / "worker"),
        ("vscode-extension", "npm test",
         ["npm", "--prefix", "vscode-extension", "test"], REPO_ROOT),
    ]
    for component, action, cmd, cwd in checks:
        rc = run_init_d(buf, component, action, cmd, cwd)
        if rc != 0:
            sys.stdout.write(buf.getvalue())
            return rc

    return 0


if __name__ == "__main__":
    sys.exit(main())
