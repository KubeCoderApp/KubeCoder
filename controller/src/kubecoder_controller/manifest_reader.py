"""Read + validate a repo's ``.kubecoder/config.yaml`` (D038) from an on-disk checkout.

The manifest is the source of truth for an environment's *shape* (D045): it is read from the
**full** working checkout on the ZFS share (there is no shallow create-time peek — the env is
built off the clone regardless, so there is nothing to pre-check). When it is absent the
controller drops a default one in via :func:`ensure_manifest` (D060), so a *missing* config is
never an error. A present-but-malformed config still raises :class:`ManifestInvalid`; at bring-up
that no longer stops the environment (D205) — it comes up in recovery mode with the refusal on its
issues channel — while on restart it is a ``422 validation-error``.
"""

from __future__ import annotations

from pathlib import Path, PurePosixPath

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
    """The manifest is present but malformed/invalid — a ``422 validation-error`` on restart, and
    RECOVERY MODE at bring-up (D205).

    The **message** names each problem and where it sits, because ``str(exc)`` is what both
    seams put in front of the operator (the only part they ever see): restart raises
    ``ProblemException(422, …, detail=str(exc))`` and bring-up stores the same string as
    ``EnvMetadata.recovery_refusal``, which the projection renders as the env's ``error`` entry.
    ``errors`` carries the same problems structurally (pydantic's error list shape) for a caller
    that wants them field-by-field."""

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


def is_primary_checkout_dir(path: str, repo: str) -> bool:
    """Does a manifest ``repos[].path`` land an extra repo IN the primary repo's checkout dir?

    Compared as a posix path, not as a string: the contract validates ``repos[].path`` as authored
    and never normalizes it, so ``'Repo/'`` and ``'Repo'`` are two distinct strings naming the one
    directory that holds the env's ``.kubecoder/config.yaml``. Case-sensitive, like the filesystem
    it decides about. The single source both slice-130 guards compare with — the admission refusal
    (:func:`podcomposer.validate_primary_repo_path`) and the dead-weight skip — so no spelling can
    walk past one of them."""
    return PurePosixPath(path) == PurePosixPath(repo_dir_name(repo))


def _format_loc(loc: tuple[int | str, ...]) -> str:
    """A pydantic error location as the authoring path an operator can find in their YAML:
    ``("repos", 0, "url")`` -> ``repos[0].url``. An empty loc (a whole-model error) is the
    document root."""
    rendered = ""
    for part in loc:
        if isinstance(part, int):
            rendered += f"[{part}]"
        else:
            rendered += f".{part}" if rendered else part
    return rendered or "(document root)"


def read_manifest_text(path: Path) -> str:
    """The manifest file's text. Raises :class:`ManifestNotFound` if it is absent."""
    if not path.is_file():
        raise ManifestNotFound(str(path))
    return path.read_text(encoding="utf-8")


def parse_manifest(text: str) -> Manifest:
    """Parse a manifest's text. Raises :class:`ManifestInvalid` if it cannot be parsed/validated."""
    try:
        raw = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        raise ManifestInvalid(f"manifest is not valid YAML: {exc}") from exc
    if raw is None or not isinstance(raw, dict):
        raise ManifestInvalid("manifest must be a YAML mapping")
    try:
        return Manifest.model_validate(raw)
    except ValidationError as exc:
        # Each model validator crafts a message naming the offending element; carry those into
        # the exception message, not only into `errors`. `str(exc)` is the problem `detail` at
        # both seams, so a message dropped here is a problem the operator cannot see.
        errors = exc.errors()
        raise ManifestInvalid(
            "manifest failed validation: "
            + "; ".join(f"{_format_loc(e['loc'])}: {e['msg']}" for e in errors),
            errors=[{"loc": list(e["loc"]), "msg": e["msg"], "type": e["type"]} for e in errors],
        ) from exc


def read_manifest(path: Path) -> Manifest:
    """Parse the manifest at ``path``. Raises :class:`ManifestNotFound` if it is absent,
    :class:`ManifestInvalid` if it cannot be parsed/validated."""
    return parse_manifest(read_manifest_text(path))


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
    the repo's own directory, the configured trust level + profile, nothing else.

    D060's ONBOARDING manifest, and only that: it is per-deployment configuration, so it is not the
    shape a refused environment falls back to — that is the constant floor
    (``podcomposer.recovery_manifest``)."""
    return Manifest(
        profile=default.profile,
        cwd=repo.split("/")[-1],
        capabilities=ManifestCapabilities(github=default.github),
    )


def ensure_manifest(path: Path, repo: str, default: DefaultManifestConfig) -> Manifest:
    """Read the on-disk manifest, or — when absent — **drop a default one in** and return it
    (option 3: onboarding without a hand-authored manifest, never an error). A present but
    malformed manifest still raises :class:`ManifestInvalid`, and is deliberately **not**
    overwritten by the default: the operator needs that file intact to fix (D205)."""
    if path.is_file():
        return read_manifest(path)
    manifest = build_default_manifest(repo, default)
    path.parent.mkdir(parents=True, exist_ok=True)
    # mode="json" so enums (github level, port types) serialise to plain strings for YAML.
    dumped = manifest.model_dump(mode="json", by_alias=True, exclude_none=True)
    path.write_text(yaml.safe_dump(dumped, sort_keys=False), encoding="utf-8")
    return manifest
