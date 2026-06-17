"""Read + validate a repo's ``.kubecoder/config.yaml`` (D038) from an on-disk checkout.

The manifest is the source of truth for an environment's *shape* (D045): it is read at
create time (from a shallow clone, for the synchronous ``422 no-config`` /
``validation-error``) and again on every reconstitution (from the working checkout on the
ZFS share). Both paths funnel through :func:`read_manifest`, which distinguishes "no
config present" (→ 422 no-config) from "config present but malformed" (→ 422
validation-error).
"""

from __future__ import annotations

from pathlib import Path

import yaml
from pydantic import ValidationError

from kubecoder_contracts import Manifest

MANIFEST_RELPATH = Path(".kubecoder/config.yaml")


class ManifestNotFound(Exception):
    """No ``.kubecoder/config.yaml`` in the checkout → ``422 no-config``."""


class ManifestInvalid(Exception):
    """The manifest is present but malformed/invalid → ``422 validation-error``.

    ``errors`` pinpoints each problem (mirrors pydantic's error list shape)."""

    def __init__(self, message: str, errors: list[dict[str, object]] | None = None) -> None:
        super().__init__(message)
        self.errors = errors or []


def manifest_path(repo_root: Path) -> Path:
    """The manifest path inside a checked-out repo root."""
    return repo_root / MANIFEST_RELPATH


def repo_checkout_dir(work_root: Path, repo: str) -> Path:
    """Where the primary repo is cloned: ``<work>/<RepoName>`` (the worker test pod's
    convention — the repo name is the last segment of ``owner/Name``)."""
    return work_root / repo.split("/")[-1]


def read_manifest(path: Path) -> Manifest:
    """Parse the manifest at ``path``. Raises :class:`ManifestNotFound` if it is absent,
    :class:`ManifestInvalid` if it cannot be parsed/validated."""
    if not path.is_file():
        raise ManifestNotFound(str(path))
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    except yaml.YAMLError as exc:
        raise ManifestInvalid(f"manifest is not valid YAML: {exc}") from exc
    if raw is None or not isinstance(raw, dict):
        raise ManifestInvalid("manifest must be a YAML mapping")
    try:
        return Manifest.model_validate(raw)
    except ValidationError as exc:
        raise ManifestInvalid(
            "manifest failed validation",
            errors=[
                {"loc": list(e["loc"]), "msg": e["msg"], "type": e["type"]}
                for e in exc.errors()
            ],
        ) from exc
