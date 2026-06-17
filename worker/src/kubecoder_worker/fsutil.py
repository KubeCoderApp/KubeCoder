"""Filesystem helpers for the shared-identity dirs (tunnel auth, Claude credential).

The shared store is a volume whose root may be owned by a different uid than the worker
(uid 1000), so ``shutil.copytree``'s directory ``copystat`` (it preserves times on the
destination dir) raises ``PermissionError``. These helpers copy contents and file mode
but never touch directory metadata, so a non-root worker can mirror into a foreign-owned
shared dir.
"""

from __future__ import annotations

import shutil
from pathlib import Path


def mirror_dir(src: Path, dst: Path) -> None:
    """Recursively copy ``src``'s contents into ``dst`` (data + file mode, no dir stat)."""

    dst.mkdir(parents=True, exist_ok=True)
    for item in sorted(src.rglob("*")):
        target = dst / item.relative_to(src)
        if item.is_dir():
            target.mkdir(parents=True, exist_ok=True)
        else:
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy(item, target)  # copies data + mode, not times/owner


def copy_file(src: Path, dst: Path, *, mode: int | None = None) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy(src, dst)
    if mode is not None:
        dst.chmod(mode)
