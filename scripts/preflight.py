#!/usr/bin/env python3
"""Pre-flight checks before running a slice.

Bundles the full workspace build and test-collection check into one script.
Silent on success; on failure, dumps the buffered output of every check (the OK
lines for earlier checks plus the captured output from the failing step). The
/run-slice pre-flight (Step 0) invokes this before any dev agent starts, so
environment drift is caught up front rather than surfacing mid-slice.

The flow — build, then test collection — is the load-bearing part. The build
step delegates to `build-all.py` (`uv sync` for the Python members plus a
`go build ./...` of the native Go worker); collection confirms the single
pytest config can gather every member's tests without an import/environment
error. (Go has no collection step — the pytest collection check exists because
the Python suite has historically broken at gather time; that failure mode
doesn't apply to `go test`.)
"""

from __future__ import annotations

import io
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

    # Test-harness readiness: the whole suite must collect cleanly. Every
    # workspace member shares one pytest config (testpaths span all four), so a
    # single collection pass at the root covers controller/worker/bot/contracts.
    rc = run_init_d(
        buf,
        "workspace",
        "pytest --co",
        ["uv", "run", "--no-sync", "pytest", "--co", "-q"],
        REPO_ROOT,
    )
    if rc != 0:
        sys.stdout.write(buf.getvalue())
        return rc

    return 0


if __name__ == "__main__":
    sys.exit(main())
