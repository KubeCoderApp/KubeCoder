"""Read + validate a repo's ``.kubecoder/config.yaml`` (D038) from an on-disk checkout.

The manifest is the source of truth for an environment's *shape* (D045): it is read from the
**full** working checkout on the ZFS share (there is no shallow create-time peek — the env is
built off the clone regardless, so there is nothing to pre-check). When it is absent the
controller drops a default one in via :func:`ensure_manifest` (D060), so a *missing* config is
never an error. A present-but-malformed config still raises :class:`ManifestInvalid`; during
bring-up the controller surfaces that asynchronously as ``environment.error`` (no synchronous
``422 validation-error`` on create any more).
"""

from __future__ import annotations

from pathlib import Path

import yaml
from pydantic import ValidationError

from kubecoder_contracts import Manifest, ManifestCapabilities

from .config import DefaultManifestConfig

MANIFEST_RELPATH = Path(".kubecoder/config.yaml")


class ManifestNotFound(Exception):
    """No ``.kubecoder/config.yaml`` in the checkout. An absent manifest is never an error:
    :func:`ensure_manifest` drops a default one in on create (D060), and the store projects a
    degraded env when a read finds none."""


class ManifestInvalid(Exception):
    """The manifest is present but malformed/invalid → ``422 validation-error``.

    ``errors`` pinpoints each problem (mirrors pydantic's error list shape)."""

    def __init__(self, message: str, errors: list[dict[str, object]] | None = None) -> None:
        super().__init__(message)
        self.errors = errors or []


def manifest_path(repo_root: Path) -> Path:
    """The manifest path inside a checked-out repo root."""
    return repo_root / MANIFEST_RELPATH


def repo_dir_name(repo: str) -> str:
    """The ``/work``-relative directory name the controller clones a repo into: the last
    segment of ``owner/Name``. The single source for this split, so the repo's checkout dir,
    the default ``cwd``, and the composed ``repo_dirs`` primary entry can never drift."""
    return repo.split("/")[-1]


def repo_checkout_dir(work_root: Path, repo: str) -> Path:
    """Where the primary repo is cloned: ``<work>/<RepoName>`` (the worker test pod's
    convention — the repo name is the last segment of ``owner/Name``)."""
    return work_root / repo_dir_name(repo)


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


def load_manifest_or_none(work_root: Path, repo: str) -> Manifest | None:
    """Read the on-disk manifest from an env's ``work/`` checkout, or ``None`` when it is absent OR
    malformed — the store-projection fault-isolation shape (a missing OR invalid on-disk manifest
    degrades to a None-manifest projection rather than raising, D045). The single reader the store
    projection AND the dead-weight detector's shared-union share (slice 058): the detector treats a
    ``None`` here as an unreadable sibling that sets the project union ``complete = False`` (M1)."""
    path = manifest_path(repo_checkout_dir(work_root, repo))
    try:
        return read_manifest(path)
    except (ManifestNotFound, ManifestInvalid):
        return None


def build_default_manifest(repo: str, default: DefaultManifestConfig) -> Manifest:
    """A sensible default manifest for a repo with no ``.kubecoder/config.yaml``: launch in
    the repo's own directory, the configured trust level + profile, nothing else."""
    return Manifest(
        profile=default.profile,
        cwd=repo.split("/")[-1],
        capabilities=ManifestCapabilities(github=default.github),
    )


def ensure_manifest(path: Path, repo: str, default: DefaultManifestConfig) -> Manifest:
    """Read the on-disk manifest, or — when absent — **drop a default one in** and return it
    (option 3: onboarding without a hand-authored manifest, never an error). A present but
    malformed manifest still raises :class:`ManifestInvalid` (→ 422 validation-error)."""
    if path.is_file():
        return read_manifest(path)
    manifest = build_default_manifest(repo, default)
    path.parent.mkdir(parents=True, exist_ok=True)
    # mode="json" so enums (github level, port types) serialise to plain strings for YAML.
    dumped = manifest.model_dump(mode="json", by_alias=True, exclude_none=True)
    path.write_text(yaml.safe_dump(dumped, sort_keys=False), encoding="utf-8")
    return manifest
